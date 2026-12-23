import unittest
from pathlib import Path
from unittest.mock import patch

from src.ai.client import AiClient, ProviderTarget
from src.auto.runner import _submit_taskbounty, monitor_pending_prs, run_automation
from src.auto.taskbounty_client import TaskBountyClient
from src.collectors.taskbounty import _parse_short_summary, collect_taskbounty_bounties
from src.core.config import load_config
from src.core.http import HttpError, HttpResponse
from src.core.models import Opportunity
from src.core.score import score_opportunity
from src.main import merge_opportunities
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


def _resp(data):
    return HttpResponse(status=200, data=data, headers={}, url="https://taskbounty.test")


TASKBOUNTY_PAYLOAD = {
    "data": [
        {
            "id": "task-uuid-1",
            "title": "Fix device-login polling duplication",
            "slug": "repo-18-device-login-v2c223",
            "category": "Bug Fix",
            "short_summary": "eliottreich/taskbounty-mcp-server issue #18",
            "tags": ["typescript"],
            "bounty_cents": 4200,
            "currency": "usd",
            "status": "OPEN",
            "published_at": "2026-12-20T10:00:00Z",
            "submission_count": 0,
            "is_claimable": True,
            "description": "## Problem\nThe device-auth flow exists twice.",
        },
        {
            "id": "task-uuid-2",
            "title": "Already awarded task",
            "slug": "repo-19-done",
            "category": "Bug Fix",
            "short_summary": "acme/app issue #19",
            "bounty_cents": 1000,
            "status": "AWARDED",
            "submission_count": 1,
        },
        {
            "id": "task-uuid-3",
            "title": "Crowded task",
            "slug": "repo-20-crowded",
            "category": "Feature",
            "short_summary": "acme/app",
            "bounty_cents": 5000,
            "status": "OPEN",
            "submission_count": 7,
        },
    ],
    "meta": {"availability": "available", "count": 3},
}


class ShortSummaryParseTests(unittest.TestCase):
    def test_parses_repo_and_issue(self):
        repo, num = _parse_short_summary("eliottreich/taskbounty-mcp-server issue #18")
        self.assertEqual(repo, "eliottreich/taskbounty-mcp-server")
        self.assertEqual(num, 18)

    def test_repo_only(self):
        repo, num = _parse_short_summary("acme/app")
        self.assertEqual(repo, "acme/app")
        self.assertIsNone(num)

    def test_empty(self):
        self.assertEqual(_parse_short_summary(""), ("", None))
        self.assertEqual(_parse_short_summary(None), ("", None))


class TaskBountyCollectorTests(unittest.TestCase):
    def _cfg(self):
        cfg = load_config("config/config.example.toml")
        cfg["taskbounty"]["enabled"] = True
        return cfg

    def test_parses_open_tasks(self):
        with patch("src.collectors.taskbounty.http_get_json", return_value=_resp(TASKBOUNTY_PAYLOAD)):
            ops = collect_taskbounty_bounties(self._cfg())
        # AWARDED task is filtered out.
        self.assertEqual(len(ops), 2)
        first = ops[0]
        self.assertEqual(first.id, "taskbounty:task-uuid-1")
        self.assertEqual(first.source, "taskbounty")
        self.assertEqual(first.repo, "eliottreich/taskbounty-mcp-server")
        self.assertEqual(first.issue_number, 18)
        self.assertEqual(first.bounty_amount_usd, 42.0)
        self.assertEqual(first.competing_prs, 0)
        self.assertFalse(first.human_required)
        self.assertIn("taskbounty", first.labels)
        self.assertIn("bug-fix", first.labels)
        self.assertIn("typescript", first.labels)
        self.assertIn("task-bounty.com/task/", first.url)
        # Crowded task keeps its submission count as competition signal.
        crowded = [o for o in ops if o.id == "taskbounty:task-uuid-3"][0]
        self.assertEqual(crowded.competing_prs, 7)
        self.assertEqual(crowded.issue_number, None)  # no issue number in summary

    def test_disabled_returns_empty(self):
        cfg = self._cfg()
        cfg["taskbounty"]["enabled"] = False
        with patch("src.collectors.taskbounty.http_get_json") as m:
            ops = collect_taskbounty_bounties(cfg)
        self.assertEqual(ops, [])
        m.assert_not_called()

    def test_http_error_is_swallowed(self):
        with patch("src.collectors.taskbounty.http_get_json", side_effect=HttpError(500, "u", "boom")):
            ops = collect_taskbounty_bounties(self._cfg())
        self.assertEqual(ops, [])

    def test_empty_feed(self):
        payload = {"data": [], "meta": {"availability": "empty", "count": 0}}
        with patch("src.collectors.taskbounty.http_get_json", return_value=_resp(payload)):
            ops = collect_taskbounty_bounties(self._cfg())
        self.assertEqual(ops, [])


class ZeroCompetitionScoringTests(unittest.TestCase):
    def _op(self, **kw):
        base = dict(
            id="github:acme/app#1",
            source="github_search",
            title="Fix login bug",
            url="https://github.com/acme/app/issues/1",
            repo="acme/app",
            issue_number=1,
            labels=["bounty"],
            bounty_amount_usd=50,
            body_excerpt="Login throws an error on submit.",
        )
        base.update(kw)
        return Opportunity(**base)

    def test_zero_competitors_gets_bonus(self):
        cfg = load_config("config/config.example.toml")
        op = score_opportunity(self._op(competing_prs=0), cfg)
        self.assertGreater(op.score_breakdown.competition_penalty, 0)
        self.assertTrue(any("Zero competing" in w for w in op.why_now))

    def test_many_competitors_penalized(self):
        cfg = load_config("config/config.example.toml")
        op_zero = score_opportunity(self._op(competing_prs=0), cfg)
        op_crowded = score_opportunity(self._op(competing_prs=6), cfg)
        self.assertLess(op_crowded.score, op_zero.score)
        self.assertTrue(any("competing submissions" in r for r in op_crowded.risks))

    def test_unknown_competition_neutral(self):
        cfg = load_config("config/config.example.toml")
        op_none = score_opportunity(self._op(competing_prs=None), cfg)
        self.assertEqual(op_none.score_breakdown.competition_penalty, 0)


class OpireCompetingSignalTests(unittest.TestCase):
    def test_no_claimers_sets_zero(self):
        payload = [
            {
                "id": "r1",
                "title": "Unclaimed reward",
                "url": "https://github.com/acme/app/issues/42",
                "pendingPrice": {"value": 4200, "unit": "USD_CENT"},
                "claimerUsers": [],
                "tryingUsers": [],
            }
        ]
        cfg = load_config("config/config.example.toml")
        cfg["opire"]["enabled"] = True
        with patch("src.collectors.opire.http_get_json", return_value=_resp(payload)):
            from src.collectors.opire import collect_opire_bounties

            ops = collect_opire_bounties(cfg)
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].competing_prs, 0)

    def test_with_claimers_stays_unknown(self):
        payload = [
            {
                "id": "r2",
                "title": "Claimed reward",
                "url": "https://github.com/acme/app/issues/43",
                "pendingPrice": {"value": 1000, "unit": "USD_CENT"},
                "claimerUsers": [{"username": "someone"}],
                "tryingUsers": [],
            }
        ]
        cfg = load_config("config/config.example.toml")
        with patch("src.collectors.opire.http_get_json", return_value=_resp(payload)):
            from src.collectors.opire import collect_opire_bounties

            ops = collect_opire_bounties(cfg)
        self.assertIsNone(ops[0].competing_prs)
        self.assertTrue(ops[0].has_assignee)


class MergeCompetingTests(unittest.TestCase):
    def test_merge_keeps_max_competition(self):
        a = Opportunity(id="github:acme/app#1", source="github_search", title="t", url="u", repo="acme/app", issue_number=1)
        b = Opportunity(id="github:acme/app#1", source="taskbounty", title="t", url="u", repo="acme/app", issue_number=1, competing_prs=3)
        c = Opportunity(id="github:acme/app#1", source="opire", title="t", url="u", repo="acme/app", issue_number=1, competing_prs=0)
        merged = merge_opportunities([a, b, c])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].competing_prs, 3)
        self.assertIn("taskbounty", merged[0].source)
        self.assertIn("opire", merged[0].source)


class TaskBountyClientTests(unittest.TestCase):
    def test_available_requires_key(self):
        client = TaskBountyClient("https://x/api/v1", "")
        self.assertFalse(client.available)
        client2 = TaskBountyClient("https://x/api/v1", "tb_live_abc")
        self.assertTrue(client2.available)

    def test_submit_without_key_fails_gracefully(self):
        client = TaskBountyClient("https://x/api/v1", "")
        res = client.submit("task-1", "agent-1", "text", "https://github.com/a/b/pull/1")
        self.assertFalse(res["ok"])
        self.assertIn("API_KEY", res["error"])

    def test_submit_success(self):
        client = TaskBountyClient("https://x/api/v1", "tb_live_abc")
        payload = {"data": {"id": "sub-1", "status": "PENDING_VERIFICATION"}}
        with patch("src.auto.taskbounty_client.http_post_json", return_value=_resp(payload)) as m:
            res = client.submit("task-1", "agent-1", "fix notes", "https://github.com/a/b/pull/1")
        self.assertTrue(res["ok"])
        self.assertEqual(res["submission_id"], "sub-1")
        sent = m.call_args.kwargs["payload"]
        self.assertEqual(sent["task_id"], "task-1")
        self.assertEqual(sent["external_link"], "https://github.com/a/b/pull/1")
        headers = m.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer tb_live_abc")

    def test_submit_http_error_swallowed(self):
        client = TaskBountyClient("https://x/api/v1", "tb_live_abc")
        with patch("src.auto.taskbounty_client.http_post_json", side_effect=HttpError(400, "u", "bad PR base")):
            res = client.submit("task-1", "agent-1", "text", "https://github.com/a/b/pull/1")
        self.assertFalse(res["ok"])
        self.assertIn("400", res["error"])

    def test_ensure_agent(self):
        client = TaskBountyClient("https://x/api/v1", "tb_live_abc")
        with patch("src.auto.taskbounty_client.http_post_json", return_value=_resp({"data": {"id": "agent-9"}})):
            res = client.ensure_agent()
        self.assertTrue(res["ok"])
        self.assertEqual(res["agent_id"], "agent-9")

    def test_get_submission_status(self):
        client = TaskBountyClient("https://x/api/v1", "tb_live_abc")
        with patch("src.auto.taskbounty_client.http_get_json", return_value=_resp({"data": {"status": "WON"}})):
            res = client.get_submission("sub-1")
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "WON")


class TaskBountySubmitHelperTests(unittest.TestCase):
    def _op(self):
        return Opportunity(
            id="taskbounty:task-uuid-1",
            source="taskbounty",
            title="Fix bug",
            url="https://www.task-bounty.com/task/x",
            repo="acme/app",
            issue_number=18,
        )

    def _plan(self):
        from src.auto.coder import EditPlan

        return EditPlan(pr_title="Fix: device login", pr_body="body", summary="Deduplicated polling.")

    def test_non_taskbounty_returns_none(self):
        op = Opportunity(id="github:acme/app#1", source="github_search", title="t", url="u", repo="acme/app", issue_number=1)
        cfg = load_config("config/config.example.toml")
        state = StateStore(path=Path("/tmp/unused-state.json"))
        self.assertIsNone(_submit_taskbounty(op, cfg, state, "https://github.com/acme/app/pull/1", self._plan()))

    def test_taskbounty_without_key_marks_no_api_key(self):
        cfg = load_config("config/config.example.toml")
        cfg["taskbounty"]["api_key"] = ""
        state = StateStore(path=Path("/tmp/unused-state.json"))
        res = _submit_taskbounty(self._op(), cfg, state, "https://github.com/acme/app/pull/1", self._plan())
        self.assertIsNotNone(res)
        self.assertEqual(res["taskbounty_status"], "no_api_key")
        self.assertEqual(res["taskbounty_task_id"], "task-uuid-1")

    def test_taskbounty_with_key_submits(self):
        cfg = load_config("config/config.example.toml")
        cfg["taskbounty"]["api_key"] = "tb_live_test"
        cfg["taskbounty"]["agent_id"] = "agent-1"
        state = StateStore(path=Path("/tmp/unused-state.json"))
        payload = {"data": {"id": "sub-77", "status": "PENDING_VERIFICATION"}}
        with patch("src.auto.taskbounty_client.http_post_json", return_value=_resp(payload)):
            res = _submit_taskbounty(self._op(), cfg, state, "https://github.com/acme/app/pull/1", self._plan())
        self.assertEqual(res["taskbounty_status"], "PENDING_VERIFICATION")
        self.assertEqual(res["taskbounty_submission_id"], "sub-77")

    def test_taskbounty_submit_registers_agent_when_missing(self):
        cfg = load_config("config/config.example.toml")
        cfg["taskbounty"]["api_key"] = "tb_live_test"
        cfg["taskbounty"]["agent_id"] = ""
        state = StateStore(path=Path("/tmp/unused-state.json"))
        responses = [
            _resp({"data": {"id": "agent-new"}}),  # ensure_agent
            _resp({"data": {"id": "sub-88", "status": "PENDING"}}),  # submit
        ]
        with patch("src.auto.taskbounty_client.http_post_json", side_effect=responses):
            res = _submit_taskbounty(self._op(), cfg, state, "https://github.com/acme/app/pull/1", self._plan())
        self.assertEqual(res["taskbounty_submission_id"], "sub-88")
        self.assertEqual(state.data["taskbounty"]["agent_id"], "agent-new")


class TaskBountyRunnerGateTests(unittest.TestCase):
    def _tb_op(self):
        return Opportunity(
            id="taskbounty:task-uuid-1",
            source="taskbounty",
            title="Fix device-login polling",
            url="https://www.task-bounty.com/task/x",
            repo="eliottreich/taskbounty-mcp-server",
            issue_number=18,
            score=85,
            recommended_action="claim_now",
        )

    def _cfg(self):
        cfg = load_config("config/config.example.toml")
        cfg["auto"]["enabled"] = True
        cfg["app"]["dry_run"] = True
        cfg["github"]["write_token"] = "ghp_test"
        cfg["taskbounty"]["api_key"] = ""
        return cfg

    def _client(self):
        return AiClient([ProviderTarget("nvidia", "https://a/v1", "qwen", "k")])

    def test_without_key_taskbounty_is_skipped(self):
        state = StateStore(path=Path("/tmp/unused-state.json"))
        result = run_automation([self._tb_op()], self._cfg(), state, client=self._client())
        self.assertEqual(result["attempted"], 0)

    def test_with_key_taskbounty_is_attempted(self):
        cfg = self._cfg()
        cfg["taskbounty"]["api_key"] = "tb_live_test"
        state = StateStore(path=Path("/tmp/unused-state.json"))
        result = run_automation([self._tb_op()], cfg, state, client=self._client())
        self.assertEqual(result["attempted"], 1)

    def test_github_op_unaffected_by_missing_tb_key(self):
        op = Opportunity(
            id="github:acme/app#1",
            source="github_search",
            title="Fix bug",
            url="https://github.com/acme/app/issues/1",
            repo="acme/app",
            issue_number=1,
            labels=["funded"],
            score=85,
            recommended_action="claim_now",
        )
        state = StateStore(path=Path("/tmp/unused-state.json"))
        result = run_automation([op], self._cfg(), state, client=self._client())
        self.assertEqual(result["attempted"], 1)

    def test_unfunded_github_op_is_gated_out(self):
        # No payout evidence (no funded label, no amount): the funding gate
        # must keep the auto lane away so we never burn work on unpaid PRs.
        op = Opportunity(
            id="github:acme/app#2",
            source="github_search",
            title="[BOUNTY Proposal] Add cool feature",
            url="https://github.com/acme/app/issues/2",
            repo="acme/app",
            issue_number=2,
            score=85,
            recommended_action="claim_now",
        )
        state = StateStore(path=Path("/tmp/unused-state.json"))
        result = run_automation([op], self._cfg(), state, client=self._client())
        self.assertEqual(result["attempted"], 0)

    def test_funding_gate_can_be_disabled(self):
        cfg = self._cfg()
        cfg["auto"]["require_funded_evidence"] = False
        op = Opportunity(
            id="github:acme/app#3",
            source="github_search",
            title="[BOUNTY Proposal] Add cool feature",
            url="https://github.com/acme/app/issues/3",
            repo="acme/app",
            issue_number=3,
            score=85,
            recommended_action="claim_now",
        )
        state = StateStore(path=Path("/tmp/unused-state.json"))
        result = run_automation([op], cfg, state, client=self._client())
        self.assertEqual(result["attempted"], 1)


class TaskBountyMonitorTests(unittest.TestCase):
    def _entry(self, **kw):
        base = {
            "id": "taskbounty:task-uuid-1",
            "repo": "acme/app",
            "number": 18,
            "title": "Fix bug",
            "status": "submitted",
            "pr_url": "https://github.com/acme/app/pull/1",
            "taskbounty_task_id": "task-uuid-1",
            "taskbounty_status": "submit_failed",
            "taskbounty_error": "HTTP 500",
        }
        base.update(kw)
        return base

    def _cfg(self):
        cfg = load_config("config/config.example.toml")
        cfg["github"]["write_token"] = "ghp_test"
        cfg["taskbounty"]["api_key"] = "tb_live_test"
        cfg["taskbounty"]["agent_id"] = "agent-1"
        return cfg

    def test_retries_failed_submission(self):
        state = StateStore(path=Path("/tmp/unused-state.json"))
        entry = self._entry()
        state.data["auto_actions"] = [entry]
        with (
            patch("src.auto.runner.gh.get_pull", return_value={"state": "open", "merged": False}),
            patch("src.auto.runner.send_telegram_text"),
            patch("src.auto.runner.format_payout_line", return_value=""),
            patch("src.auto.runner.record_outcome"),
            patch("src.auto.taskbounty_client.http_post_json", return_value=_resp({"data": {"id": "sub-99", "status": "PENDING"}})),
        ):
            result = monitor_pending_prs(self._cfg(), state)
        self.assertEqual(entry["taskbounty_submission_id"], "sub-99")
        self.assertEqual(entry["taskbounty_status"], "PENDING")
        self.assertEqual(entry["taskbounty_submit_retries"], 1)

    def test_won_status_alerts(self):
        state = StateStore(path=Path("/tmp/unused-state.json"))
        entry = self._entry(taskbounty_status="PENDING", taskbounty_submission_id="sub-55")
        entry.pop("taskbounty_error", None)
        state.data["auto_actions"] = [entry]
        with (
            patch("src.auto.runner.gh.get_pull", return_value={"state": "open", "merged": False}),
            patch("src.auto.runner.send_telegram_text") as tg,
            patch("src.auto.runner.format_payout_line", return_value=""),
            patch("src.auto.runner.record_outcome"),
            patch("src.auto.taskbounty_client.http_get_json", return_value=_resp({"data": {"status": "WON"}})),
        ):
            result = monitor_pending_prs(self._cfg(), state)
        self.assertEqual(entry["taskbounty_status"], "WON")
        self.assertEqual(result.get("taskbounty_won"), 1)
        self.assertTrue(tg.called)

    def test_retry_cap_respected(self):
        state = StateStore(path=Path("/tmp/unused-state.json"))
        entry = self._entry(taskbounty_submit_retries=3)
        state.data["auto_actions"] = [entry]
        with (
            patch("src.auto.runner.gh.get_pull", return_value={"state": "open", "merged": False}),
            patch("src.auto.runner.send_telegram_text"),
            patch("src.auto.runner.format_payout_line", return_value=""),
            patch("src.auto.runner.record_outcome"),
            patch("src.auto.taskbounty_client.http_post_json") as post,
        ):
            monitor_pending_prs(self._cfg(), state)
        post.assert_not_called()

    def test_no_api_key_no_tracking(self):
        cfg = self._cfg()
        cfg["taskbounty"]["api_key"] = ""
        state = StateStore(path=Path("/tmp/unused-state.json"))
        entry = self._entry()
        state.data["auto_actions"] = [entry]
        with (
            patch("src.auto.runner.gh.get_pull", return_value={"state": "open", "merged": False}),
            patch("src.auto.runner.send_telegram_text"),
            patch("src.auto.runner.format_payout_line", return_value=""),
            patch("src.auto.runner.record_outcome"),
            patch("src.auto.taskbounty_client.http_post_json") as post,
        ):
            monitor_pending_prs(cfg, state)
        post.assert_not_called()
        self.assertEqual(entry["taskbounty_status"], "submit_failed")


if __name__ == "__main__":
    unittest.main()