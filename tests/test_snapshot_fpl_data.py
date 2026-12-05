import unittest
from unittest.mock import Mock, patch

from model.snapshot_fpl_data import REQUEST_HEADERS, fetch


class FetchTests(unittest.TestCase):
    @patch("model.snapshot_fpl_data.requests.get")
    def test_fetch_uses_fpl_site_headers(self, get):
        response = Mock()
        response.json.return_value = {"elements": []}
        get.return_value = response

        result = fetch("bootstrap-static/")

        self.assertEqual(result, {"elements": []})
        get.assert_called_once_with(
            "https://fantasy.premierleague.com/api/bootstrap-static/",
            headers=REQUEST_HEADERS,
            timeout=60,
        )
        response.raise_for_status.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
