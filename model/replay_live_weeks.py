"""
Replays one live 2026-27 gameweek run "as if it had been run then", using only
the point-in-time archive in data/snapshots/ -- no FPL API access needed.

generate_live_strategies.py / generate_live_xg_strategy.py are written to run
once, shortly before a deadline, against the live API. If a few weeks go by
without a run, the shadow squads fall behind (a missed run cannot be made up
later from the live API, which only shows *now*). This script catches them up:
for gameweek N it hands those two scripts the snapshot taken just before N's
deadline, with the clock set to one hour before that deadline, so they plan
exactly what a normal pre-deadline run would have planned -- scoring the
previous gameweek, rolling the shadow state forward and choosing transfers.

Usage (run from the repo root, once per gameweek, oldest first):

    python model/replay_live_weeks.py --gw 8 --script strategies
    python model/replay_live_weeks.py --gw 8 --script xg
    python model/replay_live_weeks.py --gw 17 --script strategies --now   # live "next gameweek" run
    python model/replay_live_weeks.py --gw 17 --script benchmarks --now

The two scripts are separate processes because enable_xg_features() mutates
train_model's feature-column globals in place (see generate_live_xg_strategy.py).

How each input is rebuilt from snapshots
----------------------------------------
bootstrap-static / fixtures   The newest snapshot taken at or before
    (deadline - 60 minutes). data/snapshots/history/ (30-minute resolution)
    exists for the last 7 days only; before that the once-a-day anchor in
    data/snapshots/daily/ is the best point-in-time view available (it is the
    first snapshot of the deadline day, so prices and injury news can be a few
    hours older than a real pre-deadline run would have seen). A snapshot that
    already shows a fixture of the target gameweek as started is rejected and
    the previous day's anchor is used instead.

event/{gw}/live               The live endpoint cannot be reached from here and
    does not exist in the archive, but bootstrap-static carries every player's
    *cumulative* season stats. Gameweek g's stats are therefore the difference
    between the snapshot used for g+1's run and the one used for g's run (or
    the as-of snapshot itself for the latest gameweek). Cumulative stats are
    zero at the start of the season, so GW1 is the snapshot minus zero -- the
    first snapshots still carry last season's totals. Checked against the
    real per-player points already stored in live_squads_*.json for GW1-7:
    every player's points and played-flag match exactly.

Known approximation: matches rescheduled to fall between two other gameweeks'
deadlines are counted in whichever gameweek window they were actually played
in, not their official gameweek. No such case occurs in the replayed range at
the time of writing.
"""

from __future__ import annotations

import argparse
import json
import lzma
import pickle
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

SNAP_DIR = REPO / "data" / "snapshots"
MODEL_CACHE = Path.home() / ".cache" / "plfantasybot_replay_models"
DEADLINE_LEAD = timedelta(minutes=60)

CUM_INT = [
    "minutes", "goals_scored", "assists", "clean_sheets", "goals_conceded",
    "own_goals", "penalties_missed", "penalties_saved", "yellow_cards",
    "red_cards", "saves", "bonus", "bps", "total_points",
]
CUM_FLOAT = ["influence", "creativity", "threat", "ict_index"]


def _load(path: Path) -> dict:
    with lzma.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def _history_files() -> list[tuple[datetime, Path]]:
    out = []
    for path in (SNAP_DIR / "history").glob("*/*/*/*.json.xz"):
        try:
            y, m, d = (int(p) for p in path.parts[-4:-1])
            hh, mm = int(path.name[:2]), int(path.name[2:4])
            out.append((datetime(y, m, d, hh, mm, tzinfo=timezone.utc), path))
        except ValueError:
            continue
    return sorted(out)


def _gw_started(snapshot: dict, gw: int) -> bool:
    return any(f.get("event") == gw and f.get("started") for f in snapshot["fixtures"])


def snapshot_before(when: datetime, gw: int) -> tuple[dict, str]:
    """Newest archived snapshot at or before `when` that predates gw's kickoffs."""
    for taken, path in reversed(_history_files()):
        if taken <= when:
            snap = _load(path)
            if not _gw_started(snap, gw):
                return snap, f"history/{path.relative_to(SNAP_DIR / 'history')}"
    day = when.date()
    for back in range(0, 4):
        path = SNAP_DIR / "daily" / f"{day - timedelta(days=back)}.json.xz"
        if path.exists():
            snap = _load(path)
            if not _gw_started(snap, gw):
                return snap, f"daily/{path.name}"
    raise SystemExit(f"no usable snapshot before {when.isoformat()} for GW{gw}")


def deadline_of(gw: int) -> datetime:
    """A gameweek's deadline as shown in the newest snapshot (the calendar can move)."""
    latest = _load(SNAP_DIR / "latest.json.xz")
    event = next(e for e in latest["bootstrap"]["events"] if e["id"] == gw)
    return datetime.fromisoformat(event["deadline_time"].replace("Z", "+00:00"))


def snapshot_for_run(gw: int) -> tuple[dict, str, datetime]:
    """The snapshot the run for `gw` sees, and the faked clock for that run."""
    # Prefer the deadline recorded in the archive nearest the run itself, so a
    # moved deadline is honoured the way a real run would have seen it.
    deadline = deadline_of(gw)
    now = deadline - DEADLINE_LEAD
    snap, label = snapshot_before(now, gw)
    seen = next(e for e in snap["bootstrap"]["events"] if e["id"] == gw)
    seen_deadline = datetime.fromisoformat(seen["deadline_time"].replace("Z", "+00:00"))
    if seen_deadline != deadline:
        deadline = seen_deadline
        now = deadline - DEADLINE_LEAD
        snap, label = snapshot_before(now, gw)
    return snap, label, now


def _cumulative(snapshot: dict | None) -> dict[int, dict]:
    if snapshot is None:  # season start: everything is zero
        return {}
    out = {}
    for e in snapshot["bootstrap"]["elements"]:
        row = {c: int(e.get(c) or 0) for c in CUM_INT}
        row.update({c: float(e.get(c) or 0) for c in CUM_FLOAT})
        out[e["id"]] = row
    return out


def gameweek_live(gw: int, as_of: datetime, as_of_snapshot: dict) -> dict:
    """event/{gw}/live/-shaped payload derived from cumulative snapshots."""
    lo_snap = None if gw == 1 else snapshot_for_run(gw)[0]
    nxt_deadline = deadline_of(gw + 1) if gw < 38 else None
    if nxt_deadline is not None and nxt_deadline - DEADLINE_LEAD <= as_of:
        hi_snap = snapshot_for_run(gw + 1)[0]
    else:
        hi_snap = as_of_snapshot
    lo, hi = _cumulative(lo_snap), _cumulative(hi_snap)
    zero = {c: 0 for c in CUM_INT + CUM_FLOAT}
    elements = []
    for element, now_row in hi.items():
        base = lo.get(element, zero)
        stats = {c: now_row[c] - base[c] for c in CUM_INT}
        stats.update({c: round(now_row[c] - base[c], 1) for c in CUM_FLOAT})
        elements.append({"id": element, "stats": stats})
    return {"elements": elements}


class FakeDatetime(datetime):
    fake_now: datetime = datetime.now(timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.fake_now if tz is None else cls.fake_now.astimezone(tz)


def install_model_cache(train_model) -> None:
    """
    The models only ever train on completed past seasons, so they are identical
    for every replayed gameweek -- cache them rather than refit ~5 GBRs per run.
    """
    MODEL_CACHE.mkdir(parents=True, exist_ok=True)
    original = train_model.train_baseline_model

    def cached(seed: int = 42):
        key = f"{'xg' if 'expected_goals_avg3' in train_model.FEATURE_COLUMNS else 'base'}_" \
              f"{'-'.join(train_model.TRAIN_SEASONS)}_seed{seed}.pkl"
        path = MODEL_CACHE / key
        if path.exists():
            return pickle.loads(path.read_bytes())
        model = original(seed=seed)
        path.write_bytes(pickle.dumps(model))
        return model

    train_model.train_baseline_model = cached


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--gw", type=int, required=True, help="gameweek to plan for")
    parser.add_argument("--script", choices=["strategies", "xg", "benchmarks"], required=True)
    parser.add_argument("--now", action="store_true",
                        help="plan from the newest snapshot with the real clock instead of replaying a past deadline")
    args = parser.parse_args()

    if args.now:
        snap = _load(SNAP_DIR / "latest.json.xz")
        label = "latest.json.xz"
        as_of = datetime.now(timezone.utc)
    else:
        snap, label, as_of = snapshot_for_run(args.gw)
    print(f"[replay] GW{args.gw} via {args.script}: snapshot {label}, clock {as_of.isoformat()}")

    import live_pipeline
    import generate_live_strategies as gls
    import train_model

    install_model_cache(train_model)
    FakeDatetime.fake_now = as_of

    def fake_fetch(path: str, session=None):
        if path == "bootstrap-static/":
            return snap["bootstrap"]
        if path == "fixtures/":
            return snap["fixtures"]
        if path.startswith("event/") and path.endswith("/live/"):
            return gameweek_live(int(path.split("/")[1]), as_of, snap)
        raise SystemExit(f"replay has no archived equivalent for {path}")

    live_pipeline.fetch = fake_fetch
    gls.fetch = fake_fetch
    live_pipeline.datetime = FakeDatetime
    gls.datetime = FakeDatetime

    if args.script == "strategies":
        gls.main()
    elif args.script == "xg":
        import generate_live_xg_strategy as glx
        glx.fetch = fake_fetch
        glx.datetime = FakeDatetime
        glx.main()
    else:
        import generate_benchmarks as gb
        gb.fetch = fake_fetch
        gb.main()


if __name__ == "__main__":
    main()
