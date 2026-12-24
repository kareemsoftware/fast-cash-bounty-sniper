import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from src.ai.client import AiClient, ProviderTarget
from src.auto import coder
from src.auto import runner as runner_mod
from src.auto.coder import EditPlan, build_edit_messages
from src.auto.github_api import list_recent_merged_prs
from src.auto.runner import monitor_pending_prs, run_automation, run_fast_claim
from src.core.config import load_config
from src.core.models import Opportunity
from src.core.repo_health import apply_repo_health
from src.core.score import score_opportunity
from src.market.settlement import poll_market_settlements
from src.notify.alerts import maybe_alert_anomalies
from src.notify.report import build_daily_report
from src.storage.state import StateStore


def _op(number: int = 7, score: int = 92, **kw) -> Opportunity:
    base = dict(
        id=f"github:example/repo#{number}",
        source="github_search",
        title="Fix crash in parser",
        url=f"https://github.com/example/repo/issues/{number}",
        repo="example/repo",
        issue_number=number,
        labels=["bounty", "bug"],
        bounty_amount_usd=50,
        skill_tags=["python"],
        score=score,
        recommended_action="claim_now",
        body_excerpt="Parser crashes on empty input. Bounty $50.",
        claim_draft="I can fix this crash now.",
    )
    base.update(kw)
    return Opportunity(**base)


def _client() -> AiClient:
    return AiClient([ProviderTarget("nvidia", "https://a/v1", "qwen", "k")])


def _cfg() -> dict:
    cfg = load_config("config/config.example.toml")
    cfg["auto"]["enabled"] = True
    cfg["github"]["write_token"] = "ghp_test"
    return cfg


def _state() -> StateStore:
    tmp = tempfile.mkdtemp(prefix="next-test-")
    return StateStore.load(os.path.join(tmp, "state.json"))


class SettingsLockTests(unittest.TestCase):
    def test_config_defaults_for_new_features(self):
        cfg = load_config("config/config.example.toml")
        self.assertTrue(cfg["market"]["cash_only"])
        self.assertEqual(cfg["market"]["allowed_markets"], ["taskmarket"])
        self.assertTrue(cfg["auto"]["focus_on_open_prs"])
        self.assertGreaterEqual(cfg["auto"]["max_open_prs"], 1)
        self.assertTrue(cfg["fast_claim"]["enabled"])
        self.assertTrue(cfg["alerts"]["enabled"])
        self.assertGreaterEqual(cfg["repo_health"]["trust_merge_bonus"], 6)

    def test_workflow_locks_cash_only(self):
        text = Path(".github/workflows/sniper.yml").read_text(encoding="utf-8")
        self.assertIn('MARKET_CASH_ONLY: "true"', text)
        self.assertIn('MARKET_ALLOWED_MARKETS: "taskmarket"', text)


class MergeFirstTests(unittest.TestCase):
    def test_new_claims_deferred_while_open_prs_exist(self):
        cfg = _cfg()
        cfg["auto"]["max_open_prs"] = 2
        state = _state()
        state.data["auto_actions"] = [
            {"id": f"github:example/repo#{i}", "status": "submitted", "pr_url": f"https://github.com/example/repo/pull/{i}"}
            for i in (1, 2)
        ]
        res = run_automation([_op()], cfg, state, client=_client())
        self.assertEqual(res["attempted"], 0)
        self.assertEqual(res["deferred_new_for_open_prs"], 1)
        self.assertEqual(state.data["auto_actions"][0]["status"], "submitted")

    def test_no_deferral_below_limit(self):
        cfg = _cfg()
        cfg["auto"]["max_open_prs"] = 3
        state = _state()
        res = run_automation([], cfg, state, client=_client())
        self.assertNotIn("deferred_new_for_open_prs", res)


class FastClaimTests(unittest.TestCase):
    def test_fast_claim_reserves_issue_with_one_comment(self):
        cfg = _cfg()
        state = _state()
        comment = {"id": 99, "html_url": "https://github.com/example/repo/issues/7#issuecomment-99"}
        with (
            patch.object(runner_mod.gh, "get_issue", return_value={"state": "open", "body": "Parser crashes. Bounty $50."}),
            patch.object(runner_mod.gh, "find_open_pr_for_issue", return_value=None),
            patch.object(runner_mod.gh, "get_authenticated_user", return_value={"login": "me"}),
            patch.object(runner_mod.gh, "list_issue_comments", return_value=[]),
            patch.object(runner_mod.gh, "comment_on_issue", return_value=comment) as comment_mock,
        ):
            res = run_fast_claim([_op()], cfg, state)
        self.assertEqual(res["claimed"], 1)
        self.assertEqual(comment_mock.call_count, 1)
        entry = state.data["auto_actions"][0]
        self.assertEqual(entry["status"], "claimed")
        self.assertTrue(entry["fast_claim"])
        self.assertEqual(entry["retry_count"], 0)
        # The entry is reusable by the main run without a second claim comment.
        self.assertFalse(runner_mod._already_acted(state, _op().id, 2))

    def test_fast_claim_skips_confirmation_issues(self):
        cfg = _cfg()
        state = _state()
        op = _op(body_excerpt="Please confirm scope with us before opening a PR. Bounty $50.")
        with patch.object(runner_mod.gh, "comment_on_issue") as comment_mock:
            res = run_fast_claim([op], cfg, state)
        self.assertEqual(res["claimed"], 0)
        self.assertEqual(comment_mock.call_count, 0)

    def test_fast_claim_skips_existing_claim(self):
        cfg = _cfg()
        state = _state()
        with (
            patch.object(runner_mod.gh, "get_issue", return_value={"state": "open", "body": "Bounty $50."}),
            patch.object(runner_mod.gh, "find_open_pr_for_issue", return_value=None),
            patch.object(runner_mod.gh, "get_authenticated_user", return_value={"login": "me"}),
            patch.object(
                runner_mod.gh,
                "list_issue_comments",
                return_value=[{"user": {"login": "other", "type": "User"}, "body": "I will work on this", "id": 5}],
            ),
            patch.object(runner_mod.gh, "comment_on_issue") as comment_mock,
        ):
            res = run_fast_claim([_op()], cfg, state)
        self.assertEqual(res["claimed"], 0)
        self.assertEqual(comment_mock.call_count, 0)

    def test_fast_claim_gates_fiat_rail(self):
        # A fiat-rail (stripe) issue can never be paid to the bot's crypto
        # wallets, so the fast-claim lane must skip it before reserving anything.
        cfg = _cfg()
        state = _state()
        op = _op(labels=["bounty", "rail:stripe"])
        with (
            patch.object(runner_mod.gh, "get_issue", return_value={"state": "open", "body": "Bounty $50."}),
            patch.object(runner_mod.gh, "find_open_pr_for_issue", return_value=None),
            patch.object(runner_mod.gh, "get_authenticated_user", return_value={"login": "me"}),
            patch.object(runner_mod.gh, "list_issue_comments", return_value=[]),
            patch.object(runner_mod.gh, "comment_on_issue") as comment_mock,
        ):
            res = run_fast_claim([op], cfg, state)
        self.assertEqual(res["claimed"], 0)
        self.assertEqual(comment_mock.call_count, 0)


class RepoStyleTests(unittest.TestCase):
    def test_merged_pr_examples_are_fetched(self):
        payload = [
            {"title": "Fix parser", "body": "Short fix", "merged_at": "2026-12-01T00:00:00Z"},
            {"title": "Unmerged", "body": "", "merged_at": None},
            {"title": "Add tests", "body": "Tests for parser", "merged_at": "2026-11-01T00:00:00Z"},
        ]
        with patch("src.auto.github_api.http_get_json") as get_mock:
            get_mock.return_value.data = payload
            got = list_recent_merged_prs("t", "o/r", limit=3)
        self.assertEqual([x["title"] for x in got], ["Fix parser", "Add tests"])

    def test_style_examples_are_in_prompt(self):
        messages = build_edit_messages(
            _op(),
            "body",
            ["src/a.py"],
            {"src/a.py": "x = 1\n"},
            repo_style=[{"title": "Fix parser", "body": "Small scoped fix"}],
        )
        user = json.loads(messages[1]["content"])
        self.assertEqual(user["merged_pr_examples"][0]["title"], "Fix parser")
        self.assertIn("merged_pr_examples", messages[0]["content"])

    def test_generate_edit_plan_includes_style(self):
        cfg = _cfg()
        captured = {}

        class FakeClient(AiClient):
            def copy_with(self, **kwargs):
                return self

            def chat(self, messages, **kwargs):
                captured["messages"] = messages
                raise ValueError("stop")

        with (
            patch("src.auto.github_api.get_issue", return_value={"body": "Bounty $50."}),
            patch("src.auto.github_api.list_issue_comments", return_value=[]),
            patch.object(coder, "select_context_files", return_value=(["src/a.py"], {"src/a.py": "x = 1\n"})),
            patch("src.auto.github_api.list_recent_merged_prs", return_value=[{"title": "Merged PR", "body": "b"}]),
        ):
            with self.assertRaises(ValueError):
                coder.generate_edit_plan(FakeClient([ProviderTarget("nvidia", "https://a/v1", "q", "k")]), "t", "o/r", "main", _op())
        user = json.loads(captured["messages"][1]["content"])
        self.assertEqual(user["merged_pr_examples"][0]["title"], "Merged PR")


class ScoringTests(unittest.TestCase):
    def test_sandbox_risk_is_penalised(self):
        cfg = load_config("config/config.example.toml")
        plain = score_opportunity(_op(body_excerpt="Fix crash in parser. Bounty $50."), cfg)
        risky = score_opportunity(_op(body_excerpt="Fix crash in parser inside sandbox with KYC. Bounty $50."), cfg)
        self.assertLess(risky.score, plain.score)
        self.assertTrue(any("risk" in r.lower() or "complex" in r.lower() for r in risky.risks))

    def test_small_bounty_gets_bonus(self):
        cfg = load_config("config/config.example.toml")
        small = score_opportunity(_op(bounty_amount_usd=26, body_excerpt="Fix crash. $26."), cfg)
        self.assertTrue(any("Small clear payout" in w for w in small.why_now))

    def test_human_only_label_penalised(self):
        cfg = load_config("config/config.example.toml")
        plain = score_opportunity(_op(labels=["bounty"]), cfg)
        human = score_opportunity(_op(labels=["bounty", "human-only"]), cfg)
        self.assertLess(human.score, plain.score)

    def test_trusted_repo_bonus_uses_config(self):
        cfg = load_config("config/config.example.toml")
        cfg["repo_health"]["trust_merge_bonus"] = 8
        state = _state()
        state.data["repo_health_cache"] = {
            "example/repo": {
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "merged_prs": 5,
                "open_prs": 1,
            }
        }
        op = score_opportunity(_op(), cfg)
        before = op.score
        res = apply_repo_health([op], cfg, state)
        self.assertEqual(res["trusted"], 1)
        self.assertEqual(op.score, before + 8)


class CashReminderTests(unittest.TestCase):
    def test_accepted_cash_delivery_gets_one_reminder(self):
        cfg = {"market": {"enabled": True, "unpaid_reminder_hours": 24}, "telegram": {"enabled": True}}
        state = _state()
        old = (datetime.now(timezone.utc) - timedelta(hours=48)).replace(microsecond=0).isoformat()
        state.data["market_actions"] = [
            {
                "id": "fake:t1", "market": "fake", "task_id": "t1", "title": "Cash task",
                "reward": 5, "reward_unit": "usd", "status": "accepted", "settled_at": old,
            }
        ]
        with (
            patch("src.market.settlement.build_adapters", return_value=[]),
            patch("src.market.settlement.send_telegram_text", return_value=True) as send_mock,
        ):
            first = poll_market_settlements(cfg, state)
            second = poll_market_settlements(cfg, state)
        self.assertEqual(first.get("payment_reminders"), 1)
        self.assertIsNone(second.get("payment_reminders"))
        self.assertEqual(send_mock.call_count, 1)
        self.assertIn("payment_reminder_at", state.data["market_actions"][0])

    def test_accepted_credit_delivery_not_reminded(self):
        cfg = {"market": {"enabled": True, "unpaid_reminder_hours": 24}, "telegram": {"enabled": True}}
        state = _state()
        old = (datetime.now(timezone.utc) - timedelta(hours=48)).replace(microsecond=0).isoformat()
        state.data["market_actions"] = [
            {
                "id": "fake:t1", "market": "fake", "task_id": "t1", "title": "Credit task",
                "reward": 60, "reward_unit": "credits", "status": "accepted", "settled_at": old,
            }
        ]
        with (
            patch("src.market.settlement.build_adapters", return_value=[]),
            patch("src.market.settlement.send_telegram_text", return_value=True) as send_mock,
        ):
            res = poll_market_settlements(cfg, state)
        self.assertIsNone(res.get("payment_reminders"))
        self.assertEqual(send_mock.call_count, 0)


class WatchdogTests(unittest.TestCase):
    def test_stall_alert_sent_once(self):
        cfg = {
            "app": {"dry_run": False},
            "telegram": {"enabled": True},
            "alerts": {"enabled": True, "zero_actions_hours": 24},
        }
        state = _state()
        old = (datetime.now(timezone.utc) - timedelta(hours=30)).replace(microsecond=0).isoformat()
        state.data["last_progress_at"] = old
        with patch("src.notify.alerts.send_telegram_text", return_value=True) as send_mock:
            first = maybe_alert_anomalies(cfg, state, {"auto_claimed": 0, "auto_submitted": 0})
            second = maybe_alert_anomalies(cfg, state, {"auto_claimed": 0, "auto_submitted": 0})
        self.assertEqual(first["sent"], 1)
        self.assertEqual(second["sent"], 0)
        self.assertEqual(send_mock.call_count, 1)

    def test_progress_resets_stall(self):
        cfg = {
            "app": {"dry_run": False},
            "telegram": {"enabled": True},
            "alerts": {"enabled": True, "zero_actions_hours": 24},
        }
        state = _state()
        old = (datetime.now(timezone.utc) - timedelta(hours=30)).replace(microsecond=0).isoformat()
        state.data["last_progress_at"] = old
        with patch("src.notify.alerts.send_telegram_text", return_value=True) as send_mock:
            res = maybe_alert_anomalies(cfg, state, {"auto_claimed": 1})
        self.assertEqual(res["sent"], 0)
        self.assertEqual(send_mock.call_count, 0)
        self.assertNotEqual(state.data["last_progress_at"], old)

    def test_repeated_failure_alert(self):
        cfg = {
            "app": {"dry_run": False},
            "telegram": {"enabled": True},
            "alerts": {
                "enabled": True,
                "zero_actions_hours": 0,
                "repeat_failure_threshold": 3,
                "window_hours": 24,
                "repeat_alert_hours": 12,
            },
        }
        state = _state()
        now = datetime.now(timezone.utc).replace(microsecond=0)
        state.data["last_progress_at"] = now.isoformat()
        state.data["auto_actions"] = [
            {"id": f"x#{i}", "status": "failed", "failure_category": "tests_failed", "at": (now - timedelta(hours=i)).isoformat()}
            for i in range(1, 4)
        ]
        with patch("src.notify.alerts.send_telegram_text", return_value=True) as send_mock:
            res = maybe_alert_anomalies(cfg, state, {})
        self.assertEqual(res["sent"], 1)
        self.assertIn("tests_failed", send_mock.call_args[0][1])


class ReportTests(unittest.TestCase):
    def test_daily_report_shows_merge_rate_by_source(self):
        cfg = load_config("config/config.example.toml")
        state = _state()
        state.data["auto_actions"] = [
            {"id": "a#1", "source": "opire", "status": "merged", "at": "2026-12-23T00:00:00+00:00"},
            {"id": "a#2", "source": "opire", "status": "submitted", "at": "2026-12-23T00:00:00+00:00"},
            {"id": "b#3", "source": "github_search+taskbounty", "status": "closed", "at": "2026-12-23T00:00:00+00:00"},
        ]
        state.data["tag_stats"] = {"docs": {"merged": 2, "closed": 1}}
        text = build_daily_report(cfg, state)
        self.assertIn("Merge rate by source:", text)
        self.assertIn("opire 1/2 (50%)", text)
        self.assertIn("Skill-tag outcomes:", text)
        self.assertIn("docs merged 2/closed 1", text)

    def test_merged_payout_reminder_sent_once(self):
        cfg = _cfg()
        cfg["auto"]["payout_reminder_days"] = 3
        state = _state()
        old = (datetime.now(timezone.utc) - timedelta(days=5)).replace(microsecond=0).isoformat()
        state.data["auto_actions"] = [
            {
                "id": "github:example/repo#9", "status": "merged", "repo": "example/repo", "number": 9,
                "title": "Fix parser", "pr_url": "https://github.com/example/repo/pull/10", "merged_at": old,
            }
        ]
        with (
            patch.object(runner_mod.gh, "get_pull", return_value={"merged": True, "merged_at": old}),
            patch.object(runner_mod.gh, "comment_on_issue") as comment_mock,
            patch.object(runner_mod, "send_telegram_text", return_value=True) as send_mock,
        ):
            res = monitor_pending_prs(cfg, state)
        self.assertEqual(res.get("payout_reminders"), 1)
        self.assertTrue(state.data["auto_actions"][0].get("payout_reminder_sent"))
        self.assertEqual(comment_mock.call_count, 0)
        self.assertTrue(send_mock.called)


if __name__ == "__main__":
    unittest.main()
