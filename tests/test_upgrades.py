import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.ai.client import AiClient, ProviderTarget
from src.auto import followup as followup_mod
from src.auto.coder import EditPlan
from src.auto.runner import _run_repo_tests, monitor_pending_prs, run_automation
from src.auto.scope import requires_confirmation
from src.auto.testgate import is_code_file, is_test_file, verify_reproduction_tests
from src.core.config import load_config
from src.core.learning import categorize_failure, record_failure
from src.core.models import Opportunity
from src.storage.state import StateStore


def _op(number: int = 7, score: int = 92) -> Opportunity:
    return Opportunity(
        id=f"github:example/repo#{number}",
        source="github_search",
        title="Fix typo in README install guide",
        url=f"https://github.com/example/repo/issues/{number}",
        repo="example/repo",
        issue_number=number,
        labels=["bounty", "documentation"],
        bounty_amount_usd=50,
        skill_tags=["docs"],
        score=score,
        recommended_action="claim_now",
        body_excerpt="README says pip instll.",
        claim_draft="I can fix this typo now.",
    )


def _client() -> AiClient:
    return AiClient([ProviderTarget("nvidia", "https://a/v1", "qwen", "k")])


def _cfg() -> dict:
    cfg = load_config("config/config.example.toml")
    cfg["auto"]["enabled"] = True
    cfg["github"]["write_token"] = "ghp_test"
    return cfg


class ScopeDetectionTests(unittest.TestCase):
    def test_detects_confirmation_before_pr(self):
        text = "Please comment on this issue to confirm scope and AI eligibility before submitting a PR."
        self.assertIsNotNone(requires_confirmation(text))
        self.assertIsNotNone(
            requires_confirmation("Please confirm the scope with us before opening a PR.")
        )
        self.assertIsNotNone(requires_confirmation("Do not open a PR until a maintainer approves."))

    def test_ignores_ordinary_contribution_instructions(self):
        self.assertIsNone(requires_confirmation("Run the test suite before opening a PR."))
        self.assertIsNone(requires_confirmation("Please add a test and update the README."))


class ContextAndRetryTests(unittest.TestCase):
    def test_related_test_file_is_added_to_context(self):
        from src.auto import coder

        tree = [
            {"path": "trader/grid_regime.go", "size": 2000},
            {"path": "trader/grid_regime_test.go", "size": 2000},
            {"path": "README.md", "size": 100},
            {"path": "docs/unrelated.md", "size": 100},
        ]
        files = {
            "trader/grid_regime.go": "package trader\n",
            "trader/grid_regime_test.go": "package trader\nimport \"testing\"\n",
            "README.md": "# repo\n",
        }
        with (
            patch.object(coder, "get_tree", return_value=tree),
            patch.object(coder, "get_file_text", side_effect=lambda t, r, p, ref, api: files.get(p, "")),
        ):
            _paths, context = coder.select_context_files(
                "tok", "example/repo", "main", _op(), "https://api.github.com",
                issue_body="detectBoxBreakout in trader/grid_regime.go is wrong",
            )
        self.assertIn("trader/grid_regime.go", context)
        self.assertIn("trader/grid_regime_test.go", context)

    def test_empty_files_reply_is_retried(self):
        from src.auto import coder

        first = MagicMock()
        first.text = json.dumps({"files": [], "summary": "nothing"})
        second = MagicMock()
        second.text = json.dumps(
            {
                "pr_title": "fix",
                "pr_body": "Fixes #7",
                "summary": "patched",
                "files": [{"path": "a.py", "search": "x = 1", "replace": "x = 2"}],
            }
        )
        inner = MagicMock()
        inner.max_tokens = 2048
        inner.timeout = 120
        inner.chat.side_effect = [first, second]
        client = MagicMock()
        client.max_tokens = 2048
        client.timeout = 120
        client.copy_with.return_value = inner
        with (
            patch("src.auto.github_api.get_issue", return_value={"body": "bug"}),
            patch("src.auto.github_api.list_issue_comments", return_value=[]),
            patch.object(coder, "select_context_files", return_value=([], {"a.py": "x = 1"})),
        ):
            plan = coder.generate_edit_plan(client, "tok", "example/repo", "main", _op())
        self.assertEqual(inner.chat.call_count, 2)
        self.assertEqual(plan.patches, {"a.py": [("x = 1", "x = 2")]})


class CandidateVotingTests(unittest.TestCase):
    def _run(self, plans, reviews, candidates=2):
        cfg = _cfg()
        cfg["auto"]["candidates_per_task"] = candidates
        cfg["auto"]["review_min_score"] = 75
        state = StateStore(path=Path("/tmp/unused-vote.json"))
        with (
            patch.object(StateStore, "save", lambda self: None),
            patch("src.auto.runner._precheck_issue_claim", return_value=None),
            patch("src.auto.runner._repo_payout_rails", return_value=None),
            patch("src.auto.runner.gh.get_issue", return_value={"state": "open", "assignees": []}),
            patch("src.auto.runner.gh.find_open_pr_for_issue", return_value=None),
            patch("src.auto.runner.gh.comment_on_issue", return_value={"html_url": "u"}),
            patch(
                "src.auto.runner.gh.ensure_writable_target",
                return_value={"push_repo": "bot/repo", "base_repo": "example/repo", "owner": "bot", "is_fork": True},
            ),
            patch("src.auto.runner.gh.get_repo", return_value={"default_branch": "main"}),
            patch("src.auto.runner.generate_edit_plan", side_effect=plans) as gen,
            patch("src.auto.runner.review_plan", side_effect=reviews),
            patch("src.auto.runner._git", return_value=""),
            patch("src.auto.runner._validate_edits"),
            patch("src.auto.runner.write_edits", return_value=["README.md"]),
            patch("src.auto.runner.gh.create_pr", return_value={"html_url": "https://github.com/example/repo/pull/8"}) as pr,
        ):
            result = run_automation([_op()], cfg, state, client=_client())
        return result, gen, pr

    def test_highest_scoring_candidate_wins(self):
        low = EditPlan(pr_title="candidate-low", pr_body="Fixes #7", files={"README.md": "a\n"}, summary="low")
        high = EditPlan(pr_title="candidate-high", pr_body="Fixes #7", files={"README.md": "b\n"}, summary="high")
        result, gen, pr = self._run(
            [low, high],
            [
                {"approve": True, "score": 78, "issues": []},
                {"approve": True, "score": 95, "issues": []},
            ],
        )
        self.assertEqual(result["submitted"], 1)
        self.assertEqual(gen.call_count, 2)
        self.assertEqual(pr.call_args.kwargs.get("title"), "candidate-high")

    def test_excellent_candidate_stops_extra_generation(self):
        first = EditPlan(pr_title="great", pr_body="Fixes #7", files={"README.md": "a\n"}, summary="great")
        result, gen, pr = self._run(
            [first],
            [{"approve": True, "score": 95, "issues": []}],
        )
        self.assertEqual(result["submitted"], 1)
        self.assertEqual(gen.call_count, 1)
        self.assertEqual(pr.call_args.kwargs.get("title"), "great")


class ScopeFlowTests(unittest.TestCase):
    def test_confirmation_issue_posts_question_and_waits(self):
        cfg = _cfg()
        state = StateStore(path=Path("/tmp/unused-scope.json"))
        with (
            patch.object(StateStore, "save", lambda self: None),
            patch("src.auto.runner._precheck_issue_claim", return_value=None),
            patch(
                "src.auto.runner.gh.get_issue",
                return_value={
                    "state": "open",
                    "assignees": [],
                    "comments": 0,
                    "body": "Please confirm scope and payout eligibility before opening a PR.",
                },
            ),
            patch("src.auto.runner.gh.find_open_pr_for_issue", return_value=None),
            patch("src.auto.runner.gh.comment_on_issue", return_value={"id": 101, "html_url": "u#c1"}) as comment,
            patch("src.auto.runner.generate_edit_plan") as gen,
            patch("src.auto.runner.gh.create_pr") as create_pr,
        ):
            result = run_automation([_op()], cfg, state, client=_client())
        self.assertEqual(result["submitted"], 0)
        self.assertEqual(result.get("waiting"), 1)
        self.assertTrue(comment.called)
        self.assertIn("confirm", comment.call_args[0][3].lower())
        gen.assert_not_called()
        create_pr.assert_not_called()
        entry = state.data["auto_actions"][0]
        self.assertEqual(entry["status"], "awaiting_reply")
        self.assertFalse(entry["confirmed"])

    def test_maintainer_reply_confirms_entry(self):
        cfg = _cfg()
        state = StateStore(path=Path("/tmp/unused-scope.json"))
        state.data["auto_actions"] = [
            {
                "id": "github:example/repo#7",
                "repo": "example/repo",
                "number": 7,
                "status": "awaiting_reply",
                "claim": True,
                "confirmed": False,
                "seen_comment_ids": [101],
            }
        ]
        comments = [
            {"id": 101, "body": "asking", "user": {"login": "kareemsoftware"}},
            {"id": 102, "body": "Yes, scope confirmed - go ahead", "user": {"login": "maintainer", "type": "User"}},
            {"id": 103, "body": "bot noise", "user": {"login": "cla-assistant[bot]", "type": "Bot"}},
        ]
        with (
            patch("src.auto.runner.gh.get_authenticated_user", return_value={"login": "kareemsoftware"}),
            patch("src.auto.runner.gh.list_issue_comments", return_value=comments),
            patch("src.auto.runner.send_telegram_text") as notify,
        ):
            result = monitor_pending_prs(cfg, state)
        entry = state.data["auto_actions"][0]
        self.assertEqual(result["confirmed"], 1)
        self.assertTrue(entry["confirmed"])
        self.assertEqual(entry["status"], "claimed")
        self.assertEqual(entry["confirmed_by"], "maintainer")
        self.assertTrue(notify.called)

    def test_confirmed_entry_retries_without_second_claim_comment(self):
        cfg = _cfg()
        state = StateStore(path=Path("/tmp/unused-scope.json"))
        state.data["auto_actions"] = [
            {
                "id": "github:example/repo#7",
                "repo": "example/repo",
                "number": 7,
                "title": "Fix typo",
                "url": "https://github.com/example/repo/issues/7",
                "status": "claimed",
                "claim": True,
                "confirmed": True,
                "retry_count": 0,
                "skill_tags": ["docs"],
            }
        ]
        plan = EditPlan(pr_title="docs: fix", pr_body="Fixes #7", files={"README.md": "ok\n"}, summary="typo")
        with (
            patch.object(StateStore, "save", lambda self: None),
            patch("src.auto.runner._repo_payout_rails", return_value=None),
            patch("src.auto.runner.gh.get_issue", return_value={"state": "open", "assignees": [], "body": "fix typo"}),
            patch("src.auto.runner.gh.find_open_pr_for_issue", return_value=None),
            patch("src.auto.runner._precheck_issue_claim", return_value=None),
            patch("src.auto.runner.gh.ensure_writable_target", return_value={"push_repo": "bot/repo", "base_repo": "example/repo", "owner": "bot", "is_fork": True}),
            patch("src.auto.runner.gh.get_repo", return_value={"default_branch": "main"}),
            patch("src.auto.runner.generate_edit_plan", return_value=plan),
            patch("src.auto.runner.review_plan", return_value={"approve": True, "issues": []}),
            patch("src.auto.runner._git", return_value=""),
            patch("src.auto.runner._validate_edits"),
            patch("src.auto.runner.write_edits", return_value=["README.md"]),
            patch("src.auto.runner.gh.create_pr", return_value={"html_url": "https://github.com/example/repo/pull/8"}),
            patch("src.auto.runner.gh.comment_on_issue", return_value={"html_url": "c"}) as comment,
        ):
            result = run_automation([], cfg, state, client=_client())
        self.assertEqual(result["submitted"], 1)
        self.assertEqual(comment.call_count, 1)
        self.assertIn("Opened a PR", comment.call_args[0][3])


def _git_repo(tmp: str) -> Path:
    root = Path(tmp)
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t.t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t.t"}
    for args in (["init", "-q"], ["config", "user.email", "t@t.t"], ["config", "user.name", "t"]):
        subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True, env={**__import__("os").environ, **env})
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_calc.py").write_text("from calc import add\n\ndef test_exists():\n    assert add is not None\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(root), check=True, capture_output=True, env={**__import__("os").environ, **env})
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(root), check=True, capture_output=True, env={**__import__("os").environ, **env})
    return root


class TestGateTests(unittest.TestCase):
    def test_test_and_code_classification(self):
        self.assertTrue(is_test_file("tests/test_calc.py"))
        self.assertTrue(is_test_file("trader/grid_regime_test.go"))
        self.assertTrue(is_test_file("src/foo.test.ts"))
        self.assertFalse(is_test_file("calc.py"))
        self.assertTrue(is_code_file("calc.py"))
        self.assertFalse(is_code_file("README.md"))

    def test_test_that_fails_before_and_passes_after_is_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _git_repo(tmp)
            (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            (root / "tests" / "test_calc.py").write_text(
                "from calc import add\n\ndef test_exists():\n    assert add is not None\n\n"
                "def test_add():\n    assert add(2, 2) == 4\n",
                encoding="utf-8",
            )
            res = verify_reproduction_tests(root, ["calc.py", "tests/test_calc.py"], _cfg())
        self.assertTrue(res["checked"])
        self.assertEqual(res["reproduced"], 1)

    def test_code_fix_without_test_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _git_repo(tmp)
            (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                verify_reproduction_tests(root, ["calc.py"], _cfg())
        self.assertIn("no test reproducing the issue", str(ctx.exception))

    def test_test_passing_without_fix_does_not_reproduce(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _git_repo(tmp)
            (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            (root / "tests" / "test_calc.py").write_text(
                "from calc import add\n\ndef test_exists():\n    assert add is not None\n", encoding="utf-8"
            )
            with self.assertRaises(ValueError) as ctx:
                verify_reproduction_tests(root, ["calc.py", "tests/test_calc.py"], _cfg())
        self.assertIn("do not reproduce", str(ctx.exception))

    def test_docs_only_change_needs_no_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _git_repo(tmp)
            (root / "README.md").write_text("hi\n", encoding="utf-8")
            res = verify_reproduction_tests(root, ["README.md"], _cfg())
        self.assertFalse(res["checked"])


class MultiLanguageGateTests(unittest.TestCase):
    def test_go_failure_parsing(self):
        from src.auto import runner

        proc = type("P", (), {"returncode": 1, "stdout": "--- FAIL: TestBreakout (0.00s)\nFAIL\n", "stderr": ""})()
        with (
            patch.object(runner.shutil, "which", return_value="/usr/bin/go"),
            patch.object(runner.subprocess, "run", return_value=proc),
        ):
            failures = runner._go_test_outcomes(Path("/tmp"), ["trader"], 30)
        self.assertIn("trader::TestBreakout", failures)

    def test_run_repo_tests_blocks_new_go_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _git_repo(tmp)
            with (
                patch("src.auto.runner.shutil.which", return_value="/usr/bin/go"),
                patch("src.auto.runner._go_test_outcomes", side_effect=[{"trader::TestNew"}, set()]),
            ):
                with self.assertRaises(ValueError) as ctx:
                    _run_repo_tests(root, ["trader/x.go"], _cfg())
        self.assertIn("Go test failure", str(ctx.exception))

    def test_node_tests_skip_without_node_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text('{"scripts": {"test": "jest"}}', encoding="utf-8")
            _run_repo_tests(root, ["src/app.ts"], _cfg())  # must not raise or run npm


class FailureLearningTests(unittest.TestCase):
    def test_categorize_failure(self):
        self.assertEqual(categorize_failure("AI returned no file changes"), "no_changes")
        self.assertEqual(categorize_failure("review rejected (40/100): wrong line"), "review_rejected")
        self.assertEqual(categorize_failure("code fix has no test reproducing the issue"), "no_test_repro")
        self.assertEqual(categorize_failure("change introduced 1 new test failure"), "tests_failed")
        self.assertEqual(categorize_failure("All AI providers failed: nvidia: down"), "api_error")
        self.assertEqual(categorize_failure("weird thing"), "other")

    def test_failure_stats_reach_reports(self):
        from src.notify.report import build_daily_report, build_monthly_report

        state = StateStore(path=Path("/tmp/unused-fail.json"))
        cat = record_failure(state, "example/repo", ["docs"], "AI returned no file changes")
        self.assertEqual(cat, "no_changes")
        self.assertEqual(state.data["failure_stats"]["no_changes"], 1)
        self.assertEqual(state.data["repo_failure_stats"]["example/repo"]["no_changes"], 1)
        from src.core.models import utc_now_iso

        state.data["auto_actions"] = [
            {"id": "github:example/repo#1", "status": "failed", "at": utc_now_iso(), "failure_category": "no_changes", "retry_count": 1}
        ]
        cfg = _cfg()
        daily = build_daily_report(cfg, state)
        monthly = build_monthly_report(cfg, state)
        self.assertIn("Failed attempts today: 1 (no_changes 1)", daily)
        self.assertIn("Failure reasons (all-time): no_changes 1", monthly)


class FollowupTests(unittest.TestCase):
    def _entry(self, **over):
        entry = {
            "id": "github:NoFxAiOS/nofx#1669",
            "repo": "NoFxAiOS/nofx",
            "number": 1669,
            "title": "Fix breakout",
            "url": "https://github.com/NoFxAiOS/nofx/issues/1669",
            "status": "submitted",
            "pr_url": "https://github.com/NoFxAiOS/nofx/pull/1670",
            "branch": "bounty/issue-1669",
            "submitted_at": "2026-12-22T00:00:00Z",
        }
        entry.update(over)
        return entry

    def _pr(self):
        return {
            "state": "open",
            "merged": False,
            "mergeable": False,
            "mergeable_state": "dirty",
            "head": {"ref": "bounty/issue-1669", "repo": {"full_name": "kareemsoftware/nofx", "owner": {"login": "kareemsoftware"}}},
            "base": {"ref": "main"},
        }

    def test_conflicted_pr_is_rebased_and_force_pushed(self):
        entry = self._entry()
        calls = []
        cfg = _cfg()
        with (
            patch("src.auto.followup.gh.get_pull", return_value=self._pr()),
            patch("src.auto.followup._git", side_effect=lambda args, **kw: calls.append(args) or ""),
            patch("src.auto.followup.send_telegram_text") as notify,
        ):
            status = followup_mod._rebase_one(entry, cfg, "tok", "https://api.github.com", False)
        self.assertEqual(status, "rebased")
        self.assertEqual(entry["rebase_count"], 1)
        self.assertTrue(any("--force-with-lease" in c for c in calls))
        self.assertTrue(notify.called)

    def test_clean_pr_is_not_rebased(self):
        entry = self._entry()
        pr = self._pr()
        pr["mergeable"] = True
        pr["mergeable_state"] = "clean"
        with patch("src.auto.followup.gh.get_pull", return_value=pr):
            status = followup_mod._rebase_one(entry, _cfg(), "tok", "https://api.github.com", False)
        self.assertEqual(status, "clean")

    def test_maintainer_comment_produces_fix_and_reply(self):
        entry = self._entry()
        comment = {"id": 55, "body": "Please use the v2 API endpoint here", "user": {"login": "maintainer"}}
        plan = EditPlan(pr_title="t", pr_body="", files={}, patches={"trader/x.go": [("old", "new")]}, summary="use v2 API")
        git_calls = []
        cfg = _cfg()
        with (
            patch("src.auto.followup.gh.get_pull", return_value=self._pr()),
            patch.object(followup_mod, "_generate_followup_plan", return_value=plan),
            patch.object(followup_mod, "write_edits", return_value=["trader/x.go"]),
            patch.object(followup_mod, "_validate_edits"),
            patch.object(followup_mod, "_run_repo_tests"),
            patch.object(followup_mod, "_git", side_effect=lambda args, **kw: git_calls.append(args) or ""),
            patch.object(followup_mod.gh, "comment_on_issue", return_value={"id": 9}) as reply,
            patch.object(followup_mod, "send_telegram_text"),
        ):
            status = followup_mod._followup_one(entry, comment, cfg, MagicMock(), "tok", "https://api.github.com", False)
        self.assertEqual(status, "fixed")
        self.assertEqual(entry["followup_fixes"], 1)
        self.assertTrue(any("push" in c and "--force-with-lease" not in c for c in git_calls))
        self.assertIn("Done", reply.call_args[0][3])

    def test_followup_cap_respected(self):
        entry = self._entry(followup_fixes=2)
        with patch("src.auto.followup.gh.get_pull", return_value=self._pr()):
            status = followup_mod._followup_one(
                entry, {"body": "x", "user": {"login": "maintainer"}}, _cfg(), MagicMock(), "tok",
                "https://api.github.com", False,
            )
        self.assertEqual(status, "capped")

    def test_fresh_comment_triggers_one_fix_per_run(self):
        cfg = _cfg()
        state = StateStore(path=Path("/tmp/unused-followup.json"))
        state.data["auto_actions"] = [self._entry()]
        pr = self._pr()
        pr["mergeable"] = True
        pr["mergeable_state"] = "clean"
        comments = [
            {"id": 55, "body": "Please use v2", "created_at": "2026-12-22T01:00:00Z", "user": {"login": "maintainer", "type": "User"}},
        ]
        client = MagicMock()
        client.available = True
        with (
            patch("src.auto.followup.gh.get_authenticated_user", return_value={"login": "kareemsoftware"}),
            patch("src.auto.followup.gh.get_pull", return_value=pr),
            patch("src.auto.followup.gh.list_issue_comments", return_value=comments),
            patch("src.auto.followup.AiClient.from_config", return_value=client),
            patch.object(followup_mod, "_followup_one", return_value="fixed") as fix_one,
        ):
            res = followup_mod.run_pr_followup(cfg, state)
        self.assertEqual(res["fixes_pushed"], 1)
        self.assertEqual(fix_one.call_count, 1)
        self.assertIn(55, state.data["auto_actions"][0]["followup_seen_ids"])
        with (
            patch("src.auto.followup.gh.get_authenticated_user", return_value={"login": "kareemsoftware"}),
            patch("src.auto.followup.gh.get_pull", return_value=pr),
            patch("src.auto.followup.gh.list_issue_comments", return_value=comments),
            patch("src.auto.followup.AiClient.from_config", return_value=client),
            patch.object(followup_mod, "_followup_one", return_value="fixed") as fix_two,
        ):
            followup_mod.run_pr_followup(cfg, state)
        self.assertEqual(fix_two.call_count, 0)


if __name__ == "__main__":
    unittest.main()
