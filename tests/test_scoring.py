import unittest

from src.core.action_pack import build_action_pack
from src.core.config import load_config
from src.core.models import Opportunity
from src.core.score import score_opportunity


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.config = load_config("config/config.example.toml")

    def test_small_docs_bounty_is_claim_now(self):
        op = Opportunity(
            id="github:example/repo#42",
            source="github_search",
            title="Fix typo in README installation guide",
            url="https://github.com/example/repo/issues/42",
            repo="example/repo",
            issue_number=42,
            labels=["bounty", "documentation", "good first issue", "$50"],
            bounty_amount_usd=None,
            created_at="2026-12-20T10:00:00Z",
            updated_at="2026-12-21T09:00:00Z",
            has_assignee=False,
            linked_pr_count=0,
            comments_count=1,
            body_excerpt="Small typo in README. Please fix the install command. /bounty $50",
        )
        op = build_action_pack(score_opportunity(op, self.config))
        self.assertGreaterEqual(op.score, 75)
        self.assertEqual(op.recommended_action, "claim_now")
        self.assertIn("docs", op.skill_tags)
        self.assertTrue(op.claim_draft)
        self.assertTrue(op.plan_draft)

    def test_assigned_risky_issue_is_not_claim_now(self):
        op = Opportunity(
            id="github:example/repo#99",
            source="github_search",
            title="Security audit and full architecture rewrite",
            url="https://github.com/example/repo/issues/99",
            repo="example/repo",
            issue_number=99,
            labels=["bounty", "security", "$5000"],
            bounty_amount_usd=5000,
            created_at="2025-01-01T10:00:00Z",
            updated_at="2025-01-02T09:00:00Z",
            has_assignee=True,
            linked_pr_count=2,
            comments_count=15,
            body_excerpt="Major security rewrite and migration.",
        )
        op = build_action_pack(score_opportunity(op, self.config))
        self.assertLess(op.score, 55)
        self.assertNotEqual(op.recommended_action, "claim_now")
        self.assertTrue(op.risks)


if __name__ == "__main__":
    unittest.main()
