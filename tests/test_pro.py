import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.auto.runner import _validate_edits, monitor_pending_prs
from src.core.config import load_config
from src.health import run_health_checks
from src.storage.state import StateStore


class ValidateEditsTests(unittest.TestCase):
    def test_rejects_syntax_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bad.py").write_text("def broken(:\n")
            with (
                patch("src.auto.runner._git", return_value=" M bad.py\n"),
            ):
                with self.assertRaises(ValueError):
                    _validate_edits(root, ["bad.py"])

    def test_rejects_no_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("x = 1\n")
            with patch("src.auto.runner._git", return_value=""):
                with self.assertRaises(ValueError):
                    _validate_edits(root, ["a.py"])

    def test_accepts_valid_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ok.py").write_text("x = 1\n")
            with patch("src.auto.runner._git", return_value=" M ok.py\n"):
                _validate_edits(root, ["ok.py"])


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.config = load_config("config/config.example.toml")
        self.config["github"]["write_token"] = "ghp_test"
        self.state = StateStore(path=Path("/tmp/unused-monitor-state.json"))
        self.state.data["auto_actions"] = [
            {
                "id": "github:example/repo#7",
                "repo": "example/repo",
                "number": 7,
                "status": "submitted",
                "pr_url": "https://github.com/example/repo/pull/8",
            }
        ]

    def test_merged_pr_requests_payout(self):
        with (
            patch("src.auto.runner.gh.get_pull", return_value={"merged": True, "merged_at": "2026-12-22T00:00:00Z"}),
            patch("src.auto.runner.send_telegram_text") as notify,
            patch("src.auto.runner.gh.comment_on_issue") as comment,
        ):
            res = monitor_pending_prs(self.config, self.state)
        self.assertEqual(res["merged"], 1)
        entry = self.state.data["auto_actions"][0]
        self.assertEqual(entry["status"], "merged")
        self.assertTrue(entry["payout_requested"])
        self.assertTrue(notify.called)
        self.assertIn("0x336B69ce5708b83c388F9d41F1D2fA8CEB409551", comment.call_args[0][3])

    def test_closed_pr_marked(self):
        with (
            patch("src.auto.runner.gh.get_pull", return_value={"state": "closed", "merged": False}),
            patch("src.auto.runner.send_telegram_text") as notify,
        ):
            res = monitor_pending_prs(self.config, self.state)
        self.assertEqual(res["closed"], 1)
        self.assertEqual(self.state.data["auto_actions"][0]["status"], "closed")
        self.assertTrue(notify.called)

    def test_open_pr_untouched(self):
        with (
            patch("src.auto.runner.gh.get_pull", return_value={"state": "open", "merged": False}),
            patch("src.auto.runner.gh.get_authenticated_user", return_value={"login": "bot"}),
            patch("src.auto.runner.gh.list_issue_comments", return_value=[]),
        ):
            res = monitor_pending_prs(self.config, self.state)
        self.assertEqual(res["checked"], 1)
        self.assertEqual(self.state.data["auto_actions"][0]["status"], "submitted")

    def test_new_comment_on_open_pr_sends_alert(self):
        self.state.data["auto_actions"][0]["seen_comment_ids"] = [10]
        comments = [
            {"id": 11, "body": "Please use the v2 API endpoint", "html_url": "https://github.com/example/repo/pull/1#c11",
             "user": {"login": "maintainer"}},
            {"id": 12, "body": "bot reply", "html_url": "x", "user": {"login": "bot"}},
        ]
        with (
            patch("src.auto.runner.gh.get_pull", return_value={"state": "open", "merged": False}),
            patch("src.auto.runner.gh.get_authenticated_user", return_value={"login": "bot"}),
            patch("src.auto.runner.gh.list_issue_comments", return_value=comments),
            patch("src.auto.runner.send_telegram_text") as notify,
        ):
            res = monitor_pending_prs(self.config, self.state)
        self.assertEqual(res["comments_alerted"], 1)
        self.assertIn("Please use the v2 API endpoint", notify.call_args[0][1])
        self.assertIn("maintainer", notify.call_args[0][1])


class HealthTests(unittest.TestCase):
    def test_health_reports_all_checks(self):
        cfg = load_config("config/config.example.toml")
        with (
            patch("src.health.http_get_json") as get_json,
            patch("src.health.get_eth_balance", return_value=0.0),
            patch("src.health.AiClient.from_config") as from_cfg,
        ):
            get_json.return_value = type("R", (), {"data": {"login": "bot", "ok": True, "result": {"username": "b"}}})()
            client = type("C", (), {"targets": [type("T", (), {"name": "nvidia", "model": "m"})()], "available": True})()
            client.copy_with = lambda **kw: type("C2", (), {"chat": lambda self, m, max_tokens=None: type("R2", (), {"provider": "nvidia", "model": "m"})()})()
            from_cfg.return_value = client
            checks = run_health_checks(cfg)
        names = {c["name"] for c in checks}
        self.assertTrue({"github", "telegram", "ai", "payments", "rpc"}.issubset(names))


if __name__ == "__main__":
    unittest.main()
