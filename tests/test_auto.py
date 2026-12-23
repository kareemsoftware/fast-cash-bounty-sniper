import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.ai.client import AiClient, ProviderTarget
from src.auto.coder import EditPlan, _safe_rel_path, write_edits
from src.auto.runner import _claims_today, run_automation
from src.core.config import load_config
from src.core.models import Opportunity
from src.storage.state import StateStore


def setUpModule():
    global _NET_PATCHES
    _NET_PATCHES = [
        patch("src.auto.runner._precheck_issue_claim", return_value=None),
        patch("src.auto.runner._repo_payout_rails", return_value=None),
    ]
    for p in _NET_PATCHES:
        p.start()


def tearDownModule():
    for p in reversed(_NET_PATCHES):
        p.stop()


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


class CoderTests(unittest.TestCase):
    def test_safe_path_rejects_traversal(self):
        self.assertIsNone(_safe_rel_path("../evil.txt"))
        self.assertIsNone(_safe_rel_path("/etc/passwd"))
        self.assertEqual(_safe_rel_path("./README.md"), "README.md")

    def test_write_edits_only_inside_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            written = write_edits(root, {"docs/a.md": "hello"})
            self.assertEqual(written, ["docs/a.md"])
            self.assertEqual((root / "docs/a.md").read_text(), "hello")
            with self.assertRaises(ValueError):
                write_edits(root, {"../escape.txt": "bad"})


class RunnerTests(unittest.TestCase):
    def _config(self):
        cfg = load_config("config/config.example.toml")
        cfg["auto"]["enabled"] = True
        cfg["github"]["write_token"] = "ghp_test"
        return cfg

    def _client(self):
        return AiClient([ProviderTarget("nvidia", "https://a/v1", "qwen", "k")])

    def test_disabled_by_default(self):
        cfg = load_config("config/config.example.toml")
        state = StateStore(path=Path("/tmp/unused-state.json"))
        result = run_automation([_op()], cfg, state, client=self._client())
        self.assertFalse(result["enabled"])
        self.assertEqual(result["attempted"], 0)

    def test_dry_run_does_not_touch_github(self):
        cfg = self._config()
        cfg["app"]["dry_run"] = True
        state = StateStore(path=Path("/tmp/unused-state.json"))
        result = run_automation([_op()], cfg, state, client=self._client())
        self.assertTrue(result["enabled"])
        self.assertEqual(result["attempted"], 1)
        self.assertEqual(result["actions"][0]["status"], "dry_run")

    def test_full_flow_claims_and_opens_pr(self):
        cfg = self._config()
        state = StateStore(path=Path("/tmp/unused-state.json"))
        plan = EditPlan(
            pr_title="docs: fix pip install typo",
            pr_body="Fixes #7",
            files={"README.md": "pip install\n"},
            summary="typo",
        )
        with (
            patch.object(StateStore, "save", lambda self: None),
            patch("src.auto.runner.gh.get_issue", return_value={"state": "open", "assignees": []}),
            patch("src.auto.runner.gh.find_open_pr_for_issue", return_value=None),
            patch(
                "src.auto.runner.gh.comment_on_issue",
                return_value={"html_url": "https://github.com/example/repo/issues/7#c1"},
            ),
            patch(
                "src.auto.runner.gh.ensure_writable_target",
                return_value={"push_repo": "bot/repo", "base_repo": "example/repo", "owner": "bot", "is_fork": True},
            ),
            patch("src.auto.runner.gh.get_repo", return_value={"default_branch": "main"}),
            patch("src.auto.runner.generate_edit_plan", return_value=plan),
            patch("src.auto.runner.review_plan", return_value={"approve": True, "issues": []}),
            patch("src.auto.runner._git", return_value=""),
            patch("src.auto.runner._validate_edits"),
            patch("src.auto.runner.write_edits", return_value=["README.md"]),
            patch(
                "src.auto.runner.gh.create_pr",
                return_value={"html_url": "https://github.com/example/repo/pull/8"},
            ) as create_pr,
        ):
            result = run_automation([_op()], cfg, state, client=self._client())
        self.assertEqual(result["submitted"], 1)
        self.assertEqual(result["claimed"], 1)
        self.assertEqual(result["actions"][0]["pr_url"], "https://github.com/example/repo/pull/8")
        self.assertTrue(create_pr.called)
        self.assertEqual(state.data["auto_actions"][0]["number"], 7)
        self.assertEqual(_claims_today(state), 1)

    def test_opire_flow_uses_try_and_claim_commands(self):
        cfg = self._config()
        state = StateStore(path=Path("/tmp/unused-state.json"))
        op = _op(number=7)
        op.source = "opire"  # paid source: passes the funding gate
        plan = EditPlan(
            pr_title="docs: fix pip install typo",
            pr_body="Fixes #7",
            files={"README.md": "pip install\n"},
            summary="typo",
        )
        with (
            patch.object(StateStore, "save", lambda self: None),
            patch("src.auto.runner.gh.get_issue", return_value={"state": "open", "assignees": []}),
            patch("src.auto.runner.gh.find_open_pr_for_issue", return_value=None),
            patch(
                "src.auto.runner.gh.comment_on_issue",
                return_value={"html_url": "https://github.com/example/repo/issues/7#c1"},
            ) as comment,
            patch(
                "src.auto.runner.gh.ensure_writable_target",
                return_value={"push_repo": "bot/repo", "base_repo": "example/repo", "owner": "bot", "is_fork": True},
            ),
            patch("src.auto.runner.gh.get_repo", return_value={"default_branch": "main"}),
            patch("src.auto.runner.generate_edit_plan", return_value=plan),
            patch("src.auto.runner.review_plan", return_value={"approve": True, "issues": []}),
            patch("src.auto.runner._git", return_value=""),
            patch("src.auto.runner._validate_edits"),
            patch("src.auto.runner.write_edits", return_value=["README.md"]),
            patch(
                "src.auto.runner.gh.create_pr",
                return_value={"html_url": "https://github.com/example/repo/pull/8"},
            ) as create_pr,
        ):
            result = run_automation([op], cfg, state, client=self._client())
        self.assertEqual(result["submitted"], 1)
        # Opire pays only via its bot commands: /try on the issue, /claim #n in the PR.
        claim_comments = [c.args[3] for c in comment.call_args_list if "/try" in c.args[3]]
        self.assertTrue(claim_comments, "claim comment with /try was not posted")
        pr_body = create_pr.call_args.kwargs["body"]
        self.assertIn("/claim #7", pr_body)

    def test_skips_assigned_issue(self):
        cfg = self._config()
        state = StateStore(path=Path("/tmp/unused-state.json"))
        with (
            patch.object(StateStore, "save", lambda self: None),
            patch("src.auto.runner.gh.get_issue", return_value={"state": "open", "assignees": [{"login": "x"}]}),
            patch("src.auto.runner.gh.comment_on_issue") as comment,
        ):
            result = run_automation([_op()], cfg, state, client=self._client())
        self.assertEqual(result["submitted"], 0)
        self.assertEqual(result["actions"][0]["status"], "skipped")
        self.assertFalse(comment.called)

    def test_daily_limit_blocks_actions(self):
        cfg = self._config()
        cfg["auto"]["max_claims_per_day"] = 0
        state = StateStore(path=Path("/tmp/unused-state.json"))
        result = run_automation([_op()], cfg, state, client=self._client())
        self.assertEqual(result["attempted"], 0)
        self.assertTrue(any("Daily claim limit" in e for e in result["errors"]))


if __name__ == "__main__":
    unittest.main()
