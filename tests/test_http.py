import json
import unittest
from unittest.mock import patch, MagicMock

from src.core.http import HttpError, http_get_json, http_post_json


class HttpTests(unittest.TestCase):
    def test_get_json_success(self):
        fake = MagicMock()
        fake.read.return_value = b'{"ok": true, "n": 5}'
        fake.headers.get_content_charset.return_value = "utf-8"
        fake.status = 200
        cm = MagicMock()
        cm.__enter__.return_value = fake
        cm.__exit__.return_value = False
        with patch("src.core.http.urllib.request.urlopen", return_value=cm):
            resp = http_get_json("https://example.com/api", params={"q": "x y"})
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.data, {"ok": True, "n": 5})
        self.assertIn("q=x", resp.url)

    def test_get_json_http_error(self):
        import urllib.error
        err = urllib.error.HTTPError("https://example.com/api", 404, "Not Found", {}, None)
        err.read = lambda: b'{"message": "not found"}'
        err.headers = MagicMock()
        err.headers.get.return_value = None
        with patch("src.core.http.urllib.request.urlopen", side_effect=err):
            with self.assertRaises(HttpError) as ctx:
                http_get_json("https://example.com/api", retries=1)
        self.assertEqual(ctx.exception.status, 404)
        self.assertIn("not found", str(ctx.exception))

    def test_post_json(self):
        fake = MagicMock()
        fake.read.return_value = b'{"result": "ok"}'
        fake.headers.get_content_charset.return_value = "utf-8"
        fake.status = 200
        cm = MagicMock()
        cm.__enter__.return_value = fake
        cm.__exit__.return_value = False
        with patch("src.core.http.urllib.request.urlopen", return_value=cm):
            resp = http_post_json("https://example.com/api", payload={"a": 1})
        self.assertEqual(resp.data, {"result": "ok"})


if __name__ == "__main__":
    unittest.main()
