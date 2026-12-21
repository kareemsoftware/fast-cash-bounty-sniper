import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.ai.client import AiClient, ProviderTarget, resolve_provider_config
from src.auto.coder import EditPlan, write_edits
from src.auto.runner import _run_repo_tests, run_automation
from src.core.config import load_config
from src.core.learning import apply_learning, record_outcome
from src.core.models import Opportunity
from src.core.repo_meta import apply_repo_meta
from src.notify.commands import handle_command, poll_commands
from src.notify.report import build_daily_report, maybe_send_daily_report
from src.payments.wallet import check_payments
from src.storage.state import StateStore


def _op(number=1, score=80, repo="example/repo"):
    return Opportunity(
        id=f"github:{repo}#{number}",
        source="github_search",
        title="Fix typo in README",
        url=f"https://github.com/{repo}/issues/{number}",
        repo=repo,
        issue_number=number,
        labels=["bounty", "documentation"],
        bounty_amount_usd=50,
        skill_tags=["docs"],
        score=score,
        recommended_action="claim_now",
        body_excerpt="README typo.",
    )


class SearchReplaceTests(unittest.TestCase):
    def test_write_edits_applies_patch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("x = 1\ny = 2\n")
            written = write_edits(root, {}, {"a.py": [("y = 2", "y = 3")]})
            self.assertEqual(written, ["a.py"])
            self.assertEqual((root / "a.py").read_text(), "x = 1\ny = 3\n")

    def test_patch_missing_search_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("x = 1\n")
            with self.assertRaises(ValueError):
                write_edits(root, {}, {"a.py": [("not here", "x")]})


class OpenRouterProviderTests(unittest.TestCase):
    def test_openrouter_resolves_from_opencode_auth(self):
        with tempfile.TemporaryDirectory() as tmp:
            auth = Path(tmp) / "auth.json"
            auth.write_text(json.dumps({"openrouter": {"key": "sk-or-test"}}))
            with patch.dict("os.environ", {}, clear=True):
                resolved = resolve_provider_config("openrouter", {}, auth_path=auth, opencode_config_path=auth)
        self.assertEqual(resolved["api_key"], "sk-or-test")
        self.assertIn("openrouter.ai", resolved["base_url"])


class LearningTests(unittest.TestCase):
    def test_rewards_merged_repo_and_penalizes_failed(self):
        cfg = load_config("config/config.example.toml")
        state = StateStore(path=Path("/tmp/unused-learning.json"))
        record_outcome(state, "good/repo", ["docs"], "merged")
        record_outcome(state, "bad/repo", ["docs"], "closed")
        good = _op(repo="good/repo")
        bad = _op(number=2, repo="bad/repo")
        apply_learning([good, bad], state, cfg)
        self.assertGreater(good.score_breakdown.learning_adjustment, 0)
        self.assertLess(bad.score_breakdown.learning_adjustment, 0)

    def test_paused_blocks_auto(self):
        cfg = load_config("config/config.example.toml")
        cfg["auto"]["enabled"] = True
        cfg["github"]["write_token"] = "ghp_test"
        state = StateStore(path=Path("/tmp/unused-learning.json"))
        state.data["paused"] = True
        client = AiClient([ProviderTarget("nvidia", "https://a/v1", "qwen", "k")])
        res = run_automation([_op()], cfg, state, client=client)
        self.assertTrue(res.get("paused"))
        self.assertEqual(res["attempted"], 0)


class RepoMetaTests(unittest.TestCase):
    def test_archived_repo_is_skipped_and_popular_boosted(self):
        cfg = load_config("config/config.example.toml")
        state = StateStore(path=Path("/tmp/unused-meta.json"))
        with patch("src.core.repo_meta.http_get_json") as get_json:
            get_json.side_effect = [
                type("R", (), {"data": {"archived": True, "disabled": False, "stargazers_count": 5}})(),
                type("R", (), {"data": {"archived": False, "disabled": False, "stargazers_count": 500}})(),
            ]
            another = _op(number=2, repo="ok/repo")
            archived = _op(number=1, repo="old/repo")
            apply_repo_meta([archived, another], cfg, state)
        self.assertEqual(archived.recommended_action, "skip")
        self.assertIn("archived", archived.risks[0].lower())
        self.assertTrue(any("stars" in w for w in another.why_now))


class ReportAndCommandsTests(unittest.TestCase):
    def test_daily_report_contains_counts(self):
        cfg = load_config("config/config.example.toml")
        state = StateStore(path=Path("/tmp/unused-report.json"))
        state.data["runs"] = [
            {"finished_at": __import__("src.core.models", fromlist=["utc_now_iso"]).utc_now_iso(), "fetched_total": 10, "new_count": 2, "notified_count": 1, "ai_enriched": 1, "auto_claimed": 1, "auto_submitted": 1}
        ]
        text = build_daily_report(cfg, state)
        self.assertIn("Runs today: 1", text)
        self.assertIn("Claims today: 1", text)

    def test_maybe_send_daily_report_once_per_day(self):
        cfg = load_config("config/config.example.toml")
        cfg["app"]["daily_report_hour_utc"] = 0
        state = StateStore(path=Path("/tmp/unused-report.json"))
        with patch("src.notify.report.send_telegram_text", return_value=True) as send:
            first = maybe_send_daily_report(cfg, state)
            second = maybe_send_daily_report(cfg, state)
        self.assertTrue(first["sent"])
        self.assertFalse(second["sent"])
        self.assertEqual(send.call_count, 1)

    def test_commands_pause_resume_limit_status(self):
        cfg = load_config("config/config.example.toml")
        state = StateStore(path=Path("/tmp/unused-cmd.json"))
        self.assertIn("Paused", handle_command("/pause", cfg, state))
        self.assertTrue(state.data["paused"])
        self.assertIn("Resumed", handle_command("/resume", cfg, state))
        self.assertFalse(state.data["paused"])
        self.assertIn("Limit set", handle_command("/limit 2", cfg, state))
        self.assertEqual(state.data["auto_limit_override"], 2)
        self.assertIn("Bounty Sniper status", handle_command("/status", cfg, state))

    def test_poll_commands_ignores_other_chats(self):
        cfg = load_config("config/config.example.toml")
        cfg["telegram"]["bot_token"] = "tok"
        cfg["telegram"]["chat_id"] = "111"
        state = StateStore(path=Path("/tmp/unused-cmd.json"))
        fake = type(
            "R",
            (),
            {"data": {"ok": True, "result": [
                {"update_id": 5, "message": {"chat": {"id": 999}, "text": "/pause"}},
                {"update_id": 6, "message": {"chat": {"id": 111}, "text": "/status"}},
            ]}},
        )()
        with patch("src.notify.commands.http_get_json", return_value=fake), patch("src.notify.commands.send_telegram_text", return_value=True) as send:
            res = poll_commands(cfg, state)
        self.assertEqual(res["processed"], 1)
        self.assertFalse(state.data.get("paused"))
        self.assertEqual(send.call_count, 1)


class PaymentsHistoryTests(unittest.TestCase):
    def test_payment_increase_is_recorded_in_history(self):
        cfg = load_config("config/config.example.toml")
        wallet = cfg["payments"]["wallet_address"]
        state = StateStore(path=Path("/tmp/unused-payhist.json"))
        state.data["payments"] = {wallet: {"eth": 1.0, "usdc": 0.0}}
        with (
            patch("src.payments.wallet.get_eth_balance", return_value=1.25),
            patch("src.payments.wallet.get_usdc_balance", return_value=0.0),
            patch("src.payments.wallet._notify"),
        ):
            check_payments(cfg, state)
        entry = state.data["payments"][wallet]
        self.assertEqual(len(entry["history"]), 1)
        self.assertEqual(entry["history"][0]["asset"], "ETH")
        self.assertAlmostEqual(entry["history"][0]["amount"], 0.25)


class RepoTestsRunnerTests(unittest.TestCase):
    def test_skips_when_no_python_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            cfg = load_config("config/config.example.toml")
            _run_repo_tests(root, ["README.md"], cfg)  # must not raise

    def test_runs_pytest_when_tests_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            cfg = load_config("config/config.example.toml")
            fake = type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            with patch("subprocess.run", return_value=fake) as run:
                _run_repo_tests(root, ["a.py"], cfg)
            self.assertTrue(run.called)
            self.assertEqual(run.call_args[0][0][1:4], ["-m", "pytest", "-q"])


if __name__ == "__main__":
    unittest.main()
