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
        def fake_get(url, **kwargs):
            if "old/repo" in url:
                return type("R", (), {"data": {"archived": True, "disabled": False, "stargazers_count": 5}})()
            if "flaky/repo" in url:
                raise RuntimeError("transient")
            return type("R", (), {"data": {"archived": False, "disabled": False, "stargazers_count": 500}})()

        with patch("src.core.repo_meta.http_get_json", side_effect=fake_get):
            another = _op(number=2, repo="ok/repo")
            archived = _op(number=1, repo="old/repo")
            flaky = _op(number=3, repo="flaky/repo")
            apply_repo_meta([archived, another, flaky], cfg, state)
        self.assertEqual(archived.recommended_action, "skip")
        self.assertIn("archived", archived.risks[0].lower())
        self.assertTrue(any("stars" in w for w in another.why_now))
        self.assertNotIn("flaky/repo", state.data.get("repo_meta_cache", {}))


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


class ScoreAccuracyTests(unittest.TestCase):
    def test_keyword_matching_is_whole_word(self):
        from src.core.score import _contains_any
        self.assertFalse(_contains_any("the latest social update", {"test", "ci"}))
        self.assertTrue(_contains_any("add a unit test here", {"test"}))
        self.assertTrue(_contains_any("add documentation", {"documentation"}))


class ClaimSafetyTests(unittest.TestCase):
    def _cfg(self):
        cfg = load_config("config/config.example.toml")
        cfg["auto"]["enabled"] = True
        cfg["github"]["write_token"] = "ghp_test"
        return cfg

    def _client(self):
        return AiClient([ProviderTarget("nvidia", "https://a/v1", "qwen", "k")])

    def test_no_claim_comment_when_ai_returns_no_edits(self):
        cfg = self._cfg()
        state = StateStore(path=Path("/tmp/unused-claim.json"))
        empty_plan = EditPlan(pr_title="no change", pr_body="", files={}, patches={})
        with (
            patch.object(StateStore, "save", lambda self: None),
            patch("src.auto.runner.gh.get_issue", return_value={"state": "open", "assignees": []}),
            patch("src.auto.runner.gh.find_open_pr_for_issue", return_value=None),
            patch("src.auto.runner.gh.ensure_writable_target", return_value={"push_repo": "bot/repo", "base_repo": "example/repo", "owner": "bot", "is_fork": True}),
            patch("src.auto.runner.gh.get_repo", return_value={"default_branch": "main"}),
            patch("src.auto.runner.generate_edit_plan", return_value=empty_plan),
            patch("src.auto.runner.gh.comment_on_issue") as comment,
        ):
            result = run_automation([_op()], cfg, state, client=self._client())
        self.assertEqual(result["submitted"], 0)
        self.assertEqual(result["claimed"], 0)
        self.assertFalse(comment.called)
        # Failure is persisted (capped retry), but never counted as a claim.
        actions = state.data.get("auto_actions", [])
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["status"], "failed")
        self.assertFalse(actions[0].get("claim"))

    def test_claimed_issue_is_retried_without_second_claim_comment(self):
        cfg = self._cfg()
        state = StateStore(path=Path("/tmp/unused-claim.json"))
        state.data["auto_actions"] = [
            {"id": "github:example/repo#1", "repo": "example/repo", "number": 1, "title": "Fix typo in README",
             "claim": True, "at": "2026-12-21T00:00:00Z", "status": "claimed", "skill_tags": ["docs"], "retry_count": 1}
        ]
        plan = EditPlan(pr_title="docs: fix typo", pr_body="Fixes #1", files={"README.md": "ok\n"}, summary="typo")
        with (
            patch.object(StateStore, "save", lambda self: None),
            patch("src.auto.runner.gh.get_issue", return_value={"state": "open", "assignees": []}),
            patch("src.auto.runner.gh.find_open_pr_for_issue", return_value=None),
            patch("src.auto.runner.gh.ensure_writable_target", return_value={"push_repo": "bot/repo", "base_repo": "example/repo", "owner": "bot", "is_fork": True}),
            patch("src.auto.runner.gh.get_repo", return_value={"default_branch": "main"}),
            patch("src.auto.runner.generate_edit_plan", return_value=plan),
            patch("src.auto.runner.review_plan", return_value={"approve": True, "issues": []}),
            patch("src.auto.runner._git", return_value=""),
            patch("src.auto.runner._validate_edits"),
            patch("src.auto.runner.write_edits", return_value=["README.md"]),
            patch("src.auto.runner.gh.create_pr", return_value={"html_url": "https://github.com/example/repo/pull/2"}),
            patch("src.auto.runner.gh.comment_on_issue") as comment,
        ):
            result = run_automation([], cfg, state, client=self._client())
        self.assertEqual(result["submitted"], 1)
        # Only the PR link comment is posted, never a second claim comment.
        self.assertEqual(comment.call_count, 1)
        self.assertIn("Opened a PR", comment.call_args[0][3])
        self.assertEqual(state.data["auto_actions"][0]["status"], "submitted")


class ReviewGateTests(unittest.TestCase):
    def _cfg(self):
        cfg = load_config("config/config.example.toml")
        cfg["auto"]["enabled"] = True
        cfg["github"]["write_token"] = "ghp_test"
        return cfg

    def _client(self):
        return AiClient([ProviderTarget("nvidia", "https://a/v1", "qwen", "k")])

    def test_rejected_edit_is_regenerated_with_feedback(self):
        cfg = self._cfg()
        state = StateStore(path=Path("/tmp/unused-review.json"))
        good = EditPlan(pr_title="docs: fix typo", pr_body="Fixes #1", files={"README.md": "ok\n"}, summary="typo")
        feedback_seen = {}

        def fake_gen(client, token, repo, ref, op, api_base="", feedback="", deadline=None):
            feedback_seen.setdefault("calls", []).append(feedback)
            return good

        with (
            patch.object(StateStore, "save", lambda self: None),
            patch("src.auto.runner.gh.get_issue", return_value={"state": "open", "assignees": [], "body": "fix typo"}),
            patch("src.auto.runner.gh.find_open_pr_for_issue", return_value=None),
            patch("src.auto.runner.gh.ensure_writable_target", return_value={"push_repo": "bot/repo", "base_repo": "example/repo", "owner": "bot", "is_fork": True}),
            patch("src.auto.runner.gh.get_repo", return_value={"default_branch": "main"}),
            patch("src.auto.runner.generate_edit_plan", side_effect=fake_gen),
            patch("src.auto.runner.review_plan", side_effect=[
                {"approve": False, "issues": ["wrong line changed"]},
                {"approve": True, "issues": []},
            ]),
            patch("src.auto.runner._git", return_value=""),
            patch("src.auto.runner._validate_edits"),
            patch("src.auto.runner.write_edits", return_value=["README.md"]),
            patch("src.auto.runner.gh.create_pr", return_value={"html_url": "https://github.com/example/repo/pull/9"}),
            patch("src.auto.runner.gh.comment_on_issue"),
        ):
            result = run_automation([_op()], cfg, state, client=self._client())
        self.assertEqual(result["submitted"], 1)
        self.assertEqual(len(feedback_seen["calls"]), 2)
        self.assertIn("wrong line changed", feedback_seen["calls"][1])


class FailedRetryCapTests(unittest.TestCase):
    def _state_with(self, entry):
        state = StateStore(path=Path("/tmp/unused-failcap.json"))
        state.data["auto_actions"] = [entry]
        return state

    def test_failed_attempts_are_capped(self):
        from src.auto.runner import _already_acted

        state = self._state_with({"id": "github:a/b#1", "status": "failed", "retry_count": 1})
        self.assertFalse(_already_acted(state, "github:a/b#1", max_retries=2))
        state.data["auto_actions"][0]["retry_count"] = 2
        self.assertTrue(_already_acted(state, "github:a/b#1", max_retries=2))

    def test_unknown_id_is_not_blocked(self):
        from src.auto.runner import _already_acted

        state = self._state_with({"id": "github:a/b#1", "status": "failed", "retry_count": 9})
        self.assertFalse(_already_acted(state, "github:a/b#2"))


class ReviewVerdictTests(unittest.TestCase):
    def test_full_verdict_is_normalized(self):
        from src.auto.review import _normalize_verdict
        v = _normalize_verdict({
            "approve": True, "score": 92, "verdict": "complete",
            "checks": {"solves_issue": True, "correct": True, "edge_cases": True, "tests": True, "minimal_scope": True, "professional": True},
            "summary": "Fixes the issue cleanly", "issues": [],
        })
        self.assertTrue(v["approve"])
        self.assertEqual(v["score"], 92)
        self.assertEqual(v["verdict"], "complete")
        self.assertTrue(v["checks"]["tests"])

    def test_score_derived_from_checks_when_missing(self):
        from src.auto.review import _normalize_verdict
        v = _normalize_verdict({"approve": False, "checks": {"solves_issue": True, "correct": True, "edge_cases": False, "tests": False, "minimal_scope": True, "professional": True}})
        self.assertEqual(v["score"], 30 + 30 + 10 + 5)
        self.assertFalse(v["approve"])

    def test_score_is_clamped(self):
        from src.auto.review import _normalize_verdict
        self.assertEqual(_normalize_verdict({"approve": True, "score": 250})["score"], 100)
        self.assertEqual(_normalize_verdict({"approve": True, "score": -5})["score"], 0)

    def test_low_quality_blocked_even_if_approved(self):
        cfg = load_config("config/config.example.toml")
        cfg["auto"]["enabled"] = True
        cfg["github"]["write_token"] = "ghp_test"
        state = StateStore(path=Path("/tmp/unused-lowq.json"))
        plan = EditPlan(pr_title="t", pr_body="Fixes #1", files={"README.md": "ok\n"}, summary="s")
        client = AiClient([ProviderTarget("nvidia", "https://a/v1", "qwen", "k")])
        low = {"approve": True, "score": 45, "verdict": "partial", "summary": "half done", "issues": ["missing test"], "checks": {}, "unavailable": False}
        with (
            patch.object(StateStore, "save", lambda self: None),
            patch("src.auto.runner.gh.get_issue", return_value={"state": "open", "assignees": [], "body": "fix"}),
            patch("src.auto.runner.gh.find_open_pr_for_issue", return_value=None),
            patch("src.auto.runner.gh.ensure_writable_target", return_value={"push_repo": "bot/repo", "base_repo": "example/repo", "owner": "bot", "is_fork": True}),
            patch("src.auto.runner.gh.get_repo", return_value={"default_branch": "main"}),
            patch("src.auto.runner.generate_edit_plan", return_value=plan),
            patch("src.auto.runner.review_plan", return_value=low),
            patch("src.auto.runner.write_edits") as write,
            patch("src.auto.runner.gh.comment_on_issue") as comment,
            patch("src.auto.runner.gh.create_pr") as create_pr,
        ):
            result = run_automation([_op()], cfg, state, client=client)
        self.assertEqual(result["submitted"], 0)
        self.assertEqual(result["claimed"], 0)
        self.assertFalse(write.called)
        self.assertFalse(comment.called)
        self.assertFalse(create_pr.called)
        self.assertEqual(result["actions"][0]["review"]["score"], 45)
        self.assertIn("review rejected", result["actions"][0]["error"])


class MonthlyReportTests(unittest.TestCase):
    def test_monthly_report_counts_income(self):
        from src.notify.report import build_monthly_report
        cfg = load_config("config/config.example.toml")
        state = StateStore(path=Path("/tmp/unused-month.json"))
        wallet = cfg["payments"]["wallet_address"]
        pstate = StateStore(path=Path("/tmp/unused-month-pay.json"))
        pstate.data["payments"] = {wallet: {
            "eth": 0.5, "usdc": 50.0,
            "history": [{"at": __import__("src.core.models", fromlist=["utc_now_iso"]).utc_now_iso(), "asset": "USDC", "amount": 50.0}],
        }}
        text = build_monthly_report(cfg, state, pstate)
        self.assertIn("Income this month: 50 USDC", text)


class RepoTestsRunnerTests(unittest.TestCase):
    """Baseline-diff test runner: block only on NEW failures, never on
    pre-existing broken tests, and fail open when the baseline is unmeasurable."""

    def test_skips_when_no_python_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            cfg = load_config("config/config.example.toml")
            _run_repo_tests(root, ["README.md"], cfg)  # must not raise

    def test_pytest_command_tolerates_collection_errors_and_no_x(self):
        # The fix: never `-x` (stop at first failure); always use
        # --continue-on-collection-errors + --junitxml so unrelated broken tests
        # / collection errors don't block a PR.
        import xml.etree.ElementTree as ET

        def fake_run(cmd, **kwargs):
            xml_arg = next((a for a in cmd if a.startswith("--junitxml=")), None)
            if xml_arg:
                ET.ElementTree(ET.fromstring("<testsuites></testsuites>")).write(xml_arg.split("=", 1)[1])
            return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            cfg = load_config("config/config.example.toml")
            with patch("subprocess.run", side_effect=fake_run) as run:
                _run_repo_tests(root, ["a.py"], cfg)  # green suite -> no raise
            cmd = run.call_args[0][0]
            self.assertIn("pytest", cmd)
            self.assertIn("--continue-on-collection-errors", cmd)
            self.assertTrue(any(a.startswith("--junitxml=") for a in cmd))
            self.assertNotIn("-x", cmd)

    def test_fast_path_skips_baseline_when_green(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            cfg = load_config("config/config.example.toml")
            with patch("src.auto.runner._pytest_outcomes", return_value=set()) as after, \
                 patch("src.auto.runner._baseline_outcomes") as baseline:
                _run_repo_tests(root, ["a.py"], cfg)  # must not raise
            after.assert_called_once()
            baseline.assert_not_called()  # no second run needed when all green

    def test_blocks_when_change_introduces_new_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            cfg = load_config("config/config.example.toml")
            with patch("src.auto.runner._pytest_outcomes", return_value={"tests.test_x::test_new"}), \
                 patch("src.auto.runner._baseline_outcomes", return_value=set()):
                with self.assertRaises(ValueError) as ctx:
                    _run_repo_tests(root, ["a.py"], cfg)
            self.assertIn("new test failure", str(ctx.exception))

    def test_allows_when_all_failures_are_pre_existing(self):
        # optgrove scenario: baseline had 56 failures, the change fixes 8 and
        # breaks nothing -> after (48) is a subset of before (56) -> no block.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            cfg = load_config("config/config.example.toml")
            after = {"::tasks.near_miss", "tasks.vt::test_a", "tasks.vt::test_b"}
            before = after | {"tasks.vc::test_fixed_by_change"}
            with patch("src.auto.runner._pytest_outcomes", return_value=after), \
                 patch("src.auto.runner._baseline_outcomes", return_value=before):
                _run_repo_tests(root, ["a.py"], cfg)  # must not raise

    def test_fail_open_when_baseline_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            cfg = load_config("config/config.example.toml")
            with patch("src.auto.runner._pytest_outcomes", return_value={"tests.test_x::test_a"}), \
                 patch("src.auto.runner._baseline_outcomes", return_value=None):
                _run_repo_tests(root, ["a.py"], cfg)  # must not raise

    def test_fail_open_when_pytest_cannot_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            cfg = load_config("config/config.example.toml")
            with patch("src.auto.runner._pytest_outcomes", return_value=None):
                _run_repo_tests(root, ["a.py"], cfg)  # must not raise


if __name__ == "__main__":
    unittest.main()
