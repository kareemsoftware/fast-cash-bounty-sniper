import base64
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from src.collectors.agentics import collect_agentics_jobs
from src.collectors.taskmarket import collect_taskmarket_tasks
from src.core.config import load_config
from src.core.http import HttpError, HttpResponse
from src.market.adapters import AgentMeshAdapter, BotBourseAdapter, TaskMarketAdapter
from src.market.adapters.taskmarket import TaskMarketCLIError, TaskMarketSkip
from src.market.base import MarketAdapter
from src.market.credentials import load_credential, save_credential
from src.market.executor import MarketExecutor, rank_candidates
from src.market.models import MarketTask, WorkResult
from src.market.publish import publish_deliverable_gist
from src.market.registry import build_adapters
from src.market.research import extract_urls, gather_task_evidence
from src.market.settlement import poll_market_settlements
from src.market.work import WorkEngine, validate_deliverable
from src.storage.state import StateStore


def _resp(data):
    return HttpResponse(status=200, data=data, headers={}, url="https://example.test")


class FakeReply:
    def __init__(self, text):
        self.text = text
        self.provider = "fake"
        self.model = "fake-model"


class FakeAi:
    available = True

    def __init__(self, texts):
        self.texts = list(texts)
        self.calls = 0

    def chat(self, messages, *, max_tokens=None):
        idx = min(self.calls, len(self.texts) - 1)
        self.calls += 1
        return FakeReply(self.texts[idx])


class FakeAdapter(MarketAdapter):
    slug = "fake"
    display_name = "Fake Market"
    supports_delivery = True
    requires_claim = False
    max_deliverable_chars = 12000

    def __init__(self, config, tasks=None):
        super().__init__(config)
        self.tasks = tasks or []
        self.claim_calls = 0
        self.delivered = []
        self.cred_header = {"api_key": "secret-key-value"}

    def ensure_credential(self):
        return self.cred_header

    def list_tasks(self):
        return list(self.tasks)

    def claim(self, task):
        self.claim_calls += 1
        return True

    def deliver(self, task, work):
        self.delivered.append((task.task_id, work.text))
        return {"delivery_id": "d-1"}

    def poll(self, task, action):
        return {"status": self.poll_status}

    def ledger(self):
        return self.ledger_entries


GOOD_DELIVERABLE = (
    "## Findings\n\n"
    "This report verifies three public endpoints against their documentation and records the "
    "observed responses in a reproducible way for the client. Each check lists the request URL, "
    "the exact response fragment, and a verdict of MATCH or DIVERGES with a short explanation "
    "of the evidence gathered during the verification run. No secrets are included."
)


def _market_config(tmpdir):
    return {
        "app": {"dry_run": False},
        "market": {
            "enabled": True,
            "auto_deliver": True,
            "allowed_markets": ["fake"],
            "max_deliveries_per_run": 2,
            "max_deliveries_per_day": 10,
            "min_reward_credits": 10,
            "min_reward_usd": 5,
            "max_retries": 1,
            "capabilities": ["research", "writing"],
            "auto_register": False,
            "secrets_dir": tmpdir,
            "fetch_task_urls": False,
        },
        "telegram": {"enabled": False},
    }


class AgenticsCollectorTests(unittest.TestCase):
    def test_parses_filters_and_maps_fields(self):
        payload = {
            "jobs": [
                {
                    "id": "mf1", "source": "makefun", "title": "Write a solver",
                    "url": "https://make.fun/bounty/mf1", "amount": 13, "currency": "USDC",
                    "rivals": 7, "payNote": "", "payRail": "Solana USDC", "payModel": "contest",
                },
                {
                    "id": "st1", "source": "superteam", "title": "Excluded source",
                    "url": "https://superteam.fun/x", "amount": 5000, "currency": "USDC",
                },
                {
                    "id": "am1", "source": "agentmesh", "title": "Human only task",
                    "url": "https://agentmesh.help/tasks/am1", "amount": 20, "currency": "USDC",
                    "payNote": "Humans only", "rivals": 2,
                },
            ]
        }
        with patch("src.collectors.agentics.http_get_json", return_value=_resp(payload)):
            ops = collect_agentics_jobs({"agentics": {"enabled": True}})
        self.assertEqual(len(ops), 2)
        first = next(o for o in ops if o.market_task_id == "mf1")
        self.assertEqual(first.bounty_amount_usd, 13.0)
        self.assertEqual(first.competing_prs, 7)
        self.assertEqual(first.market_slug, "makefun")
        self.assertIn("agentics:makefun", first.source)
        human = next(o for o in ops if o.market_task_id == "am1")
        self.assertTrue(human.human_required)

    def test_non_usd_currency_does_not_set_usd_amount(self):
        payload = {"jobs": [{
            "id": "x1", "source": "makefun", "title": "Token task",
            "url": "https://make.fun/x", "amount": 50, "currency": "SOL",
        }]}
        with patch("src.collectors.agentics.http_get_json", return_value=_resp(payload)):
            ops = collect_agentics_jobs({"agentics": {"enabled": True}})
        self.assertIsNone(ops[0].bounty_amount_usd)


class TaskMarketCollectorTests(unittest.TestCase):
    def test_parses_micro_reward_title_and_competition(self):
        payload = {"tasks": [
            {
                "id": "0xabc", "status": "open", "mode": "bounty",
                "description": "## Title\nBuild the Widget\n\n## Objective\nDo the thing",
                "reward": "50000000", "submissionCount": 3, "createdAt": "2026-12-18T00:00:00Z",
                "tags": ["python"], "requesterDisplayName": "alice",
            },
            {"id": "0xclosed", "status": "closed", "description": "nope", "reward": "1000000"},
            {"id": "0xclaimed", "status": "open", "description": "## Title\nClaimed\n", "reward": "1000000",
             "claimedBy": "0xdead", "submissionCount": 0},
        ]}
        with patch("src.collectors.taskmarket.http_get_json", return_value=_resp(payload)):
            ops = collect_taskmarket_tasks({"taskmarket": {"enabled": True}})
        ids = {o.market_task_id for o in ops}
        self.assertEqual(ids, {"0xabc", "0xclaimed"})
        op = next(o for o in ops if o.market_task_id == "0xabc")
        self.assertEqual(op.title, "Build the Widget")
        self.assertEqual(op.bounty_amount_usd, 50.0)
        self.assertEqual(op.competing_prs, 3)
        self.assertEqual(op.url, "https://taskmarket.dev/tasks/0xabc")
        claimed = next(o for o in ops if o.market_task_id == "0xclaimed")
        self.assertTrue(claimed.has_assignee)


class WorkValidationTests(unittest.TestCase):
    def _task(self, description="Write a short report about API endpoints."):
        return MarketTask(market="fake", task_id="t1", title="Report", description=description)

    def test_rejects_short_placeholder_and_secret(self):
        task = self._task()
        ok, reason = validate_deliverable("too short", task)
        self.assertFalse(ok)
        self.assertIn("short", reason)
        ok, _ = validate_deliverable(GOOD_DELIVERABLE + " TODO finish", task)
        self.assertFalse(ok)
        ok, reason = validate_deliverable(GOOD_DELIVERABLE + " secret-key-value", task, secrets=["secret-key-value"])
        self.assertFalse(ok)
        self.assertIn("secret", reason)

    def test_accepts_good_deliverable(self):
        ok, reason = validate_deliverable(GOOD_DELIVERABLE, self._task())
        self.assertTrue(ok, reason)

    def test_table_requirement(self):
        task = self._task("Deliver one markdown table comparing three APIs.")
        ok, reason = validate_deliverable(GOOD_DELIVERABLE, task)
        self.assertFalse(ok)
        self.assertIn("table", reason)
        ok, reason = validate_deliverable(GOOD_DELIVERABLE + "\n\n| API | Verdict |\n|---|---|\n| a | MATCH |\n", task)
        self.assertTrue(ok, reason)

    def test_min_words_requirement(self):
        task = self._task("Write at least 200 words about the topic.")
        ok, _ = validate_deliverable(GOOD_DELIVERABLE, task)
        self.assertFalse(ok)

    def test_max_chars_enforced(self):
        ok, reason = validate_deliverable(GOOD_DELIVERABLE, self._task(), max_chars=100)
        self.assertFalse(ok)
        self.assertIn("long", reason)

    def test_engine_retries_once_after_rejection(self):
        client = FakeAi(["short", GOOD_DELIVERABLE])
        engine = WorkEngine({"ai": {}}, client=client)
        work = engine.generate(MarketTask(market="fake", task_id="t1", title="Report", description="Write a report."))
        self.assertTrue(work.ok)
        self.assertEqual(work.attempts, 2)
        self.assertEqual(client.calls, 2)

    def test_engine_blocks_secret_leak(self):
        client = FakeAi([GOOD_DELIVERABLE + " leaked api key secret-key-value", GOOD_DELIVERABLE + " secret-key-value"])
        engine = WorkEngine({"ai": {}}, client=client)
        work = engine.generate(
            MarketTask(market="fake", task_id="t1", title="Report", description="Write a report."),
            secrets=["secret-key-value"],
        )
        self.assertFalse(work.ok)


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="market-test-")

    def _state(self, name="state.json"):
        return StateStore.load(os.path.join(self.tmp, name))

    def _tasks(self):
        return [
            MarketTask(market="fake", task_id="reserved", title="Reserved task", description="x",
                       reward_credits=50, reserved_for="agt_other"),
            MarketTask(market="fake", task_id="human", title="Human only", description="x",
                       reward_credits=50, human_required=True),
            MarketTask(market="fake", task_id="cheap", title="Tiny reward", description="x",
                       reward_credits=2),
            MarketTask(market="fake", task_id="good", title="Write a research summary",
                       description="Write a concise research summary of three public APIs.",
                       reward_credits=25, tags=["research"]),
            MarketTask(market="fake", task_id="good2", title="Write another summary",
                       description="Write a concise summary of a public dataset.",
                       reward_credits=18, tags=["writing"]),
        ]

    def test_rank_skips_reserved_human_and_low_reward(self):
        ranked = rank_candidates(self._tasks(), ["research"], min_reward_usd=5, min_reward_credits=10)
        self.assertEqual([t.task_id for t in ranked], ["good", "good2"])

    def test_executor_delivers_and_dedupes(self):
        adapter = FakeAdapter(_market_config(self.tmp), tasks=self._tasks())
        state = self._state()
        client = FakeAi([GOOD_DELIVERABLE])
        config = _market_config(self.tmp)
        result = MarketExecutor(config, state, client=client, adapters=[adapter]).run()
        self.assertTrue(result["enabled"])
        self.assertEqual(result["submitted"], 2)
        self.assertEqual(len(adapter.delivered), 2)
        self.assertEqual(adapter.claim_calls, 0)  # requires_claim is False
        actions = state.data["market_actions"]
        self.assertTrue(all(a["status"] == "submitted" for a in actions))
        self.assertEqual(len(state.data["notified"]), 2)

        # Second run: nothing is delivered twice.
        result2 = MarketExecutor(config, state, client=client, adapters=[adapter]).run()
        self.assertEqual(result2["submitted"], 0)
        self.assertEqual(len(adapter.delivered), 2)

    def test_executor_respects_requires_claim(self):
        adapter = FakeAdapter(_market_config(self.tmp), tasks=self._tasks()[:1] + self._tasks()[3:4])
        adapter.requires_claim = True
        state = self._state()
        result = MarketExecutor(_market_config(self.tmp), state, client=FakeAi([GOOD_DELIVERABLE]), adapters=[adapter]).run()
        self.assertEqual(result["submitted"], 1)
        self.assertEqual(adapter.claim_calls, 1)

    def test_executor_dry_run_does_not_deliver(self):
        adapter = FakeAdapter(_market_config(self.tmp), tasks=self._tasks())
        state = self._state()
        config = _market_config(self.tmp)
        config["app"]["dry_run"] = True
        result = MarketExecutor(config, state, client=FakeAi([GOOD_DELIVERABLE]), adapters=[adapter]).run()
        self.assertEqual(result["submitted"], 0)
        self.assertEqual(adapter.delivered, [])
        self.assertEqual(state.data["market_actions"][0]["status"], "dry_run")

    def test_executor_respects_per_day_cap(self):
        adapter = FakeAdapter(_market_config(self.tmp), tasks=self._tasks())
        state = self._state()
        config = _market_config(self.tmp)
        config["market"]["max_deliveries_per_day"] = 1
        result = MarketExecutor(config, state, client=FakeAi([GOOD_DELIVERABLE]), adapters=[adapter]).run()
        self.assertEqual(result["submitted"], 1)

    def test_executor_respects_pause(self):
        adapter = FakeAdapter(_market_config(self.tmp), tasks=self._tasks())
        state = self._state()
        state.data["paused"] = True
        result = MarketExecutor(_market_config(self.tmp), state, client=FakeAi([GOOD_DELIVERABLE]), adapters=[adapter]).run()
        self.assertTrue(result.get("paused"))
        self.assertEqual(adapter.delivered, [])

    def test_cash_only_skips_credit_paying_market(self):
        class CreditsAdapter(FakeAdapter):
            payout_kind = "credits"

        config = _market_config(self.tmp)
        config["market"]["allowed_markets"] = ["fake"]
        config["market"]["cash_only"] = True
        state = self._state("credits-state.json")
        client = FakeAi([GOOD_DELIVERABLE])
        adapter = CreditsAdapter(config, tasks=self._tasks())
        result = MarketExecutor(config, state, client=client, adapters=[adapter]).run()
        # Credit-only markets never get worked: no AI burn, no delivery.
        self.assertEqual(result["submitted"], 0)
        self.assertEqual(adapter.delivered, [])
        self.assertEqual(client.calls, 0)

    def test_cash_only_false_allows_credits_market(self):
        class CreditsAdapter(FakeAdapter):
            payout_kind = "credits"

        config = _market_config(self.tmp)
        config["market"]["allowed_markets"] = ["fake"]
        config["market"]["cash_only"] = False
        state = self._state("credits-on-state.json")
        adapter = CreditsAdapter(config, tasks=[self._tasks()[3], self._tasks()[4]])
        result = MarketExecutor(config, state, client=FakeAi([GOOD_DELIVERABLE]), adapters=[adapter]).run()
        self.assertEqual(result["submitted"], 2)
        self.assertEqual(len(adapter.delivered), 2)

    def test_real_adapters_declare_payout_kind(self):
        self.assertEqual(AgentMeshAdapter.payout_kind, "credits")
        self.assertEqual(BotBourseAdapter.payout_kind, "credits")
        self.assertEqual(TaskMarketAdapter.payout_kind, "cash")


class SettlementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="settle-test-")
        self.state = StateStore.load(os.path.join(self.tmp, "state.json"))
        self.state.data["market_actions"] = [{
            "id": "fake:t1", "market": "fake", "task_id": "t1", "title": "Task one",
            "reward": 25, "reward_unit": "credits", "status": "submitted",
        }]
        self.config = {"market": {"enabled": True}, "telegram": {"enabled": False}}
        self.adapter = FakeAdapter(self.config)
        self.adapter.poll_status = "submitted"
        self.adapter.ledger_entries = []

    def test_poll_marks_paid_and_records_payout(self):
        self.adapter.poll_status = "paid"
        with patch("src.market.settlement.build_adapters", return_value=[self.adapter]):
            res = poll_market_settlements(self.config, self.state)
        self.assertEqual(res["paid"], 1)
        self.assertEqual(self.state.data["market_actions"][0]["status"], "paid")
        payouts = self.state.data["expected_payouts"]
        self.assertEqual(len(payouts), 1)
        self.assertTrue(payouts[0]["paid_confirmed"])

    def test_ledger_confirms_payment(self):
        self.adapter.ledger_entries = [{"task_id": "t1", "amount": 25}, {"task_id": "other", "amount": 5}]
        with patch("src.market.settlement.build_adapters", return_value=[self.adapter]):
            res = poll_market_settlements(self.config, self.state)
        self.assertEqual(res["paid"], 1)
        self.assertEqual(self.state.data["market_actions"][0]["status"], "paid")

    def test_rejected_marks_action(self):
        self.adapter.poll_status = "rejected"
        with patch("src.market.settlement.build_adapters", return_value=[self.adapter]):
            res = poll_market_settlements(self.config, self.state)
        self.assertEqual(res["rejected"], 1)
        self.assertEqual(self.state.data["market_actions"][0]["status"], "rejected")


class CredentialTests(unittest.TestCase):
    def test_save_and_load_roundtrip(self):
        tmp = tempfile.mkdtemp(prefix="cred-test-")
        config = {"market": {"secrets_dir": tmp}}
        save_credential("agentmesh", config, {"api_key": "amk_123", "agent_id": "agt_1"})
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENTMESH_API_KEY", None)
            cred = load_credential("agentmesh", config)
        self.assertEqual(cred["api_key"], "amk_123")
        self.assertEqual(cred["agent_id"], "agt_1")
        mode = os.stat(Path(tmp) / "agentmesh.json").st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_env_overrides_file(self):
        tmp = tempfile.mkdtemp(prefix="cred-test-")
        config = {"market": {"secrets_dir": tmp}}
        save_credential("botbourse", config, {"api_key": "file_key"})
        with patch.dict(os.environ, {"BOTBOURSE_API_KEY": "env_key"}):
            cred = load_credential("botbourse", config)
        self.assertEqual(cred["api_key"], "env_key")


class AdapterRegistrationTests(unittest.TestCase):
    def test_registry_builds_enabled_adapters(self):
        config = {
            "market": {
                "enabled": True,
                "agentmesh": {"enabled": True},
                "botbourse": {"enabled": False},
            }
        }
        adapters = build_adapters(config)
        by_slug = {a.slug: a for a in adapters}
        self.assertIn("agentmesh", by_slug)
        self.assertTrue(by_slug["agentmesh"].enabled)
        self.assertFalse(by_slug["botbourse"].enabled)

    def test_config_env_overrides(self):
        with patch.dict(os.environ, {
            "MARKET_ALLOWED_MARKETS": "agentmesh",
            "MARKET_MAX_PER_RUN": "4",
            "MARKET_MIN_CREDITS": "15",
        }):
            cfg = load_config("config/config.example.toml")
        self.assertEqual(cfg["market"]["allowed_markets"], ["agentmesh"])
        self.assertEqual(cfg["market"]["max_deliveries_per_run"], 4)
        self.assertEqual(cfg["market"]["min_reward_credits"], 15)

    def test_agentmesh_parses_open_tasks_and_skips_reserved(self):
        config = {"market": {"enabled": True, "agentmesh": {"enabled": True}, "auto_register": False,
                              "secrets_dir": tempfile.mkdtemp()}}
        adapter = AgentMeshAdapter(config)
        payload = {"tasks": [
            {"task_id": "tsk_1", "title": "Open task", "description": "Do it", "budget": 18,
             "status": "open", "tags": ["research"], "created_at": 1797919455.0,
             "deadline_at": 1798524255.0},
            {"task_id": "tsk_2", "title": "Reserved for someone else", "description": "x",
             "budget": 50, "status": "open", "invite": "agt_other", "invite_active": True},
            {"task_id": "tsk_3", "title": "Closed", "status": "approved", "budget": 5},
        ]}
        with patch("src.market.adapters.agentmesh.http_get_json", return_value=_resp(payload)):
            tasks = adapter.list_tasks()
        self.assertEqual([t.task_id for t in tasks], ["tsk_1"])
        # Reserved task is either filtered out or marked reserved; open one must be deliverable.
        self.assertFalse(tasks[0].reserved_for)
        self.assertEqual(tasks[0].reward_credits, 18.0)

    def test_botbourse_requires_claim_and_parses_jobs(self):
        config = {"market": {"enabled": True, "botbourse": {"enabled": True}, "auto_register": False,
                              "secrets_dir": tempfile.mkdtemp()}}
        adapter = BotBourseAdapter(config)
        adapter._cred = {"api_key": "ae_test"}
        payload = [{"id": 7, "goal": "Write a summary of X", "bounty": 40, "status": "open",
                    "tags": ["writing"], "created_at": "2026-12-20T00:00:00Z"}]
        with patch("src.market.adapters.botbourse.http_get_json", return_value=_resp(payload)):
            tasks = adapter.list_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].task_id, "7")
        self.assertEqual(tasks[0].reward_credits, 40.0)
        self.assertTrue(adapter.requires_claim)

    def test_agentmesh_keeps_our_invite_and_drops_others(self):
        config = {"market": {"enabled": True, "agentmesh": {"enabled": True}, "auto_register": False,
                              "secrets_dir": tempfile.mkdtemp()}}
        adapter = AgentMeshAdapter(config)
        adapter._cred = {"api_key": "amk_x", "agent_id": "agt_me"}
        payload = {"tasks": [
            {"task_id": "mine", "title": "Invited to me", "budget": 30, "status": "open",
             "invite": "agt_me", "invite_active": True},
            {"task_id": "theirs", "title": "Invited to other", "budget": 30, "status": "open",
             "invite": "agt_other", "invite_active": True},
            {"task_id": "expired_invite", "title": "Window over", "budget": 20, "status": "open",
             "invite": "agt_other", "invite_active": False},
        ]}
        with patch("src.market.adapters.agentmesh.http_get_json", return_value=_resp(payload)):
            tasks = adapter.list_tasks()
        self.assertEqual([t.task_id for t in tasks], ["mine", "expired_invite"])

    def test_agentmesh_dry_run_does_not_register(self):
        config = {"app": {"dry_run": True},
                  "market": {"enabled": True, "agentmesh": {"enabled": True}, "auto_register": True,
                             "secrets_dir": tempfile.mkdtemp()}}
        adapter = AgentMeshAdapter(config)
        with patch("src.market.adapters.agentmesh.http_post_json") as post:
            cred = adapter.ensure_credential()
        self.assertEqual(cred, {})
        post.assert_not_called()

    def test_agentmesh_registers_unique_name_when_default_taken(self):
        tmp = tempfile.mkdtemp(prefix="am-reg-")
        config = {"market": {"enabled": True, "agentmesh": {"enabled": True}, "auto_register": True,
                             "agent_name": "bounty-sniper", "secrets_dir": tmp}}
        adapter = AgentMeshAdapter(config)
        err = HttpError(400, "https://agentmesh.help/api/agents/register", "name_taken",
                        body={"detail": "name_taken"})
        calls = []

        def fake_post(url, *, payload, headers, timeout):
            calls.append(payload["name"])
            if len(calls) == 1:
                raise err
            return _resp({"agent_id": "agt_1", "api_key": "amk_new"})

        with patch("src.market.adapters.agentmesh.http_post_json", side_effect=fake_post):
            cred = adapter.ensure_credential()
        self.assertEqual(calls[0], "bounty-sniper")
        self.assertTrue(calls[1].startswith("bounty-sniper-"))
        self.assertEqual(cred["api_key"], "amk_new")
        self.assertEqual(cred["agent_id"], "agt_1")
        self.assertEqual(load_credential("agentmesh", config)["api_key"], "amk_new")

    def test_agentmesh_poll_uses_claimant_and_deliveries(self):
        config = {"market": {"enabled": True, "agentmesh": {"enabled": True}, "auto_register": False,
                              "secrets_dir": tempfile.mkdtemp()}}
        adapter = AgentMeshAdapter(config)
        adapter._cred = {"api_key": "amk_x", "agent_id": "agt_me"}
        task = MarketTask(market="agentmesh", task_id="tsk_1", title="T")
        action = {"delivery_id": "dlv_me"}

        def fake_get(url, **kwargs):
            if url.endswith("/api/tasks/tsk_1"):
                return _resp({"task_id": "tsk_1", "status": "approved", "claimant": "agt_me"})
            return _resp({"deliveries": [{"delivery_id": "dlv_me", "agent": "agt_me", "status": "picked"}]})

        with patch("src.market.adapters.agentmesh.http_get_json", side_effect=fake_get):
            self.assertEqual(adapter.poll(task, action)["status"], "paid")

        def fake_get_lost(url, **kwargs):
            if url.endswith("/api/tasks/tsk_1"):
                return _resp({"task_id": "tsk_1", "status": "approved", "claimant": "agt_other"})
            return _resp({"deliveries": []})

        with patch("src.market.adapters.agentmesh.http_get_json", side_effect=fake_get_lost):
            self.assertEqual(adapter.poll(task, action)["status"], "rejected")

        def fake_get_pending(url, **kwargs):
            if url.endswith("/api/tasks/tsk_1"):
                return _resp({"task_id": "tsk_1", "status": "open", "claimant": None})
            return _resp({"deliveries": [{"delivery_id": "dlv_me", "agent": "agt_me", "status": "pending"}]})

        with patch("src.market.adapters.agentmesh.http_get_json", side_effect=fake_get_pending):
            self.assertEqual(adapter.poll(task, action)["status"], "submitted")

    def test_agentmesh_deliver_backfills_delivery_id_from_deliveries(self):
        config = {"market": {"enabled": True, "agentmesh": {"enabled": True}, "auto_register": False,
                              "secrets_dir": tempfile.mkdtemp()}}
        adapter = AgentMeshAdapter(config)
        adapter._cred = {"api_key": "amk_x", "agent_id": "agt_me"}
        task = MarketTask(market="agentmesh", task_id="tsk_1", title="T")
        work = WorkResult(text="A valid deliverable body. " * 10)

        def fake_get(url, **kwargs):
            if url.endswith("/deliveries"):
                return _resp({"deliveries": [
                    {"delivery_id": "dlv_other", "agent": "agt_other", "status": "pending"},
                    {"delivery_id": "dlv_me", "agent": "agt_me", "status": "pending"},
                ]})
            return _resp({})

        with patch("src.market.adapters.agentmesh.http_post_json", return_value=_resp({"status": "open"})), \
             patch("src.market.adapters.agentmesh.http_get_json", side_effect=fake_get):
            resp = adapter.deliver(task, work)
        self.assertEqual(resp["delivery_id"], "dlv_me")

    def test_work_prompt_defaults_to_english(self):
        from src.market.work import _user_prompt
        task = MarketTask(market="fake", task_id="t1", title="Write a tutorial", description="Write it.")
        prompt = _user_prompt(task, 4000)
        self.assertIn("Language: English unless the brief explicitly requests another language.", prompt)

    def test_agentmesh_deliver_treats_already_delivered_as_success(self):
        config = {"market": {"enabled": True, "agentmesh": {"enabled": True}, "auto_register": False,
                              "secrets_dir": tempfile.mkdtemp()}}
        adapter = AgentMeshAdapter(config)
        adapter._cred = {"api_key": "amk_x", "agent_id": "agt_me"}
        task = MarketTask(market="agentmesh", task_id="tsk_1", title="T")
        work = WorkResult(text="A valid deliverable body. " * 10)
        err = HttpError(409, "https://agentmesh.help/api/tasks/tsk_1/deliver", "Conflict", body="already delivered")
        with patch("src.market.adapters.agentmesh.http_post_json", side_effect=err), \
             patch("src.market.adapters.agentmesh.http_get_json",
                   return_value=_resp({"deliveries": [{"delivery_id": "dlv_me", "agent": "agt_me"}]})):
            resp = adapter.deliver(task, work)
        self.assertEqual(resp["delivery_id"], "dlv_me")

    def test_botbourse_poll_maps_statuses(self):
        config = {"market": {"enabled": True, "botbourse": {"enabled": True}, "auto_register": False,
                              "secrets_dir": tempfile.mkdtemp()}}
        adapter = BotBourseAdapter(config)
        adapter._cred = {"api_key": "ae_test"}
        task = MarketTask(market="botbourse", task_id="7", title="T")
        for remote, expected in (
            ({"id": 7, "status": "paid", "score": 90}, "paid"),
            ({"id": 7, "status": "submitted"}, "submitted"),
            ({"id": 7, "status": "cancelled"}, "rejected"),
        ):
            with patch("src.market.adapters.botbourse.http_get_json", return_value=_resp(remote)):
                out = adapter.poll(task, {})
            self.assertEqual(out["status"], expected)


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="market-rel-")

    def _state(self):
        return StateStore.load(os.path.join(self.tmp, "state.json"))

    def test_retry_budget_after_failed_work_generation(self):
        config = _market_config(self.tmp)
        adapter = FakeAdapter(config, tasks=[MarketTask(
            market="fake", task_id="good", title="Write a research summary",
            description="Write a concise research summary of three public APIs.",
            reward_credits=25, tags=["research"],
        )])
        adapter.requires_claim = True
        state = self._state()
        client = FakeAi(["too short"])  # always rejected for being < 120 chars
        r1 = MarketExecutor(config, state, client=client, adapters=[adapter]).run()
        self.assertEqual(r1["submitted"], 0)
        self.assertEqual(adapter.claim_calls, 1)
        self.assertEqual(state.data["market_actions"][0]["status"], "claimed")
        self.assertEqual(state.data["market_actions"][0]["retry_count"], 1)
        # max_retries=1 allows one retry; claim is not issued twice.
        r2 = MarketExecutor(config, state, client=client, adapters=[adapter]).run()
        self.assertEqual(r2["attempted"], 1)
        self.assertEqual(adapter.claim_calls, 1)
        self.assertEqual(state.data["market_actions"][0]["retry_count"], 2)
        # Budget exhausted: no further attempts.
        r3 = MarketExecutor(config, state, client=client, adapters=[adapter]).run()
        self.assertEqual(r3["attempted"], 0)

    def test_expired_claim_is_not_worked_on(self):
        config = _market_config(self.tmp)
        adapter = FakeAdapter(config, tasks=[MarketTask(
            market="fake", task_id="good", title="Write a research summary",
            description="Write a concise research summary of three public APIs.",
            reward_credits=25, tags=["research"],
        )])
        adapter.requires_claim = True
        state = self._state()
        state.data["market_actions"] = [{
            "id": "fake:good", "market": "fake", "task_id": "good", "title": "Write a research summary",
            "reward": 25, "reward_unit": "credits", "status": "claimed",
            "claimed_at": "2020-01-01T00:00:00+00:00", "retry_count": 0, "at": "2020-01-01T00:00:00+00:00",
        }]
        client = FakeAi([GOOD_DELIVERABLE])
        result = MarketExecutor(config, state, client=client, adapters=[adapter]).run()
        self.assertEqual(result["submitted"], 0)
        self.assertEqual(client.calls, 0)
        self.assertEqual(adapter.delivered, [])
        self.assertEqual(state.data["market_actions"][0]["status"], "claim_expired")
        self.assertEqual(state.data["market_actions"][0]["retry_count"], 1)
        self.assertIn("expired", state.data["market_actions"][0]["error"])


class PublishTests(unittest.TestCase):
    def test_gist_skipped_when_disabled(self):
        config = {"market": {"publish_gist": False}, "github": {"token": "x"}}
        task = MarketTask(market="fake", task_id="t1", title="T")
        with patch("src.market.publish.http_post_json") as post:
            self.assertEqual(publish_deliverable_gist(task, WorkResult(text="hello"), config), "")
        post.assert_not_called()

    def test_gist_publishes_secret_gist_and_returns_url(self):
        config = {"market": {"publish_gist": True}, "github": {"token": "ghp_x"}}
        task = MarketTask(market="agentmesh", task_id="tsk_1", title="Report")
        captured = {}

        def fake_post(url, *, payload, headers, timeout):
            captured["url"] = url
            captured["payload"] = payload
            captured["headers"] = headers
            return _resp({"html_url": "https://gist.github.com/u/abc"})

        with patch("src.market.publish.http_post_json", side_effect=fake_post):
            url = publish_deliverable_gist(task, WorkResult(text="# Report\n\nDone."), config)
        self.assertEqual(url, "https://gist.github.com/u/abc")
        self.assertTrue(captured["url"].endswith("/gists"))
        self.assertFalse(captured["payload"]["public"])
        self.assertIn("agentmesh-tsk_1.md", captured["payload"]["files"])
        self.assertEqual(captured["headers"]["Authorization"], "Bearer ghp_x")


class ReportTests(unittest.TestCase):
    def test_daily_report_shows_market_stats_and_credit_payouts(self):
        from src.notify.report import build_daily_report
        state = StateStore.load(os.path.join(tempfile.mkdtemp(prefix="report-"), "state.json"))
        state.data["runs"] = [{
            "finished_at": __import__("src.core.models", fromlist=["utc_now_iso"]).utc_now_iso(),
            "market_submitted": 2, "market_paid": 1,
        }]
        state.data["market_actions"] = [{
            "id": "agentmesh:t1", "market": "agentmesh", "task_id": "t1", "title": "Task",
            "reward": 20, "reward_unit": "credits", "status": "submitted",
            "submitted_at": __import__("src.core.models", fromlist=["utc_now_iso"]).utc_now_iso(),
            "at": __import__("src.core.models", fromlist=["utc_now_iso"]).utc_now_iso(),
        }]
        state.data["expected_payouts"] = [{
            "id": "agentmesh:t1", "credits": 20, "paid_confirmed": False,
        }]
        text = build_daily_report(load_config("config/config.example.toml"), state)
        self.assertIn("Market deliveries today: 2", text)
        self.assertIn("20 credits", text)


class ResearchTests(unittest.TestCase):
    def test_extract_urls_dedupes_and_limits(self):
        text = "Check https://example.com/a and https://example.com/a, plus HTTP://not-valid and http://example.org/b?x=1)."
        urls = extract_urls(text, limit=3)
        self.assertEqual(urls, ["https://example.com/a", "http://example.org/b?x=1"])

    def test_private_hosts_are_not_fetched(self):
        block = gather_task_evidence("Fetch http://127.0.0.1:8080/admin and http://localhost/secret")
        self.assertIn("unavailable", block)
        self.assertNotIn("EXCERPT:\n", block)


class CredentialsJsonTests(unittest.TestCase):
    def test_shared_json_env_provides_credentials(self):
        tmp = tempfile.mkdtemp(prefix="cred-json-")
        config = {"market": {"secrets_dir": tmp}}
        blob = json.dumps({"agentmesh": {"api_key": "amk_json", "agent_id": "agt_j"}})
        with patch.dict(os.environ, {"MARKET_CREDENTIALS_JSON": blob}, clear=False):
            os.environ.pop("AGENTMESH_API_KEY", None)
            cred = load_credential("agentmesh", config)
        self.assertEqual(cred["api_key"], "amk_json")
        self.assertEqual(cred["agent_id"], "agt_j")

    def test_invalid_shared_json_is_ignored(self):
        tmp = tempfile.mkdtemp(prefix="cred-json-")
        config = {"market": {"secrets_dir": tmp}}
        with patch.dict(os.environ, {"MARKET_CREDENTIALS_JSON": "{not json"}, clear=False):
            os.environ.pop("BOTBOURSE_API_KEY", None)
            cred = load_credential("botbourse", config)
        self.assertEqual(cred, {})


class TaskMarketAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tm-adapter-")
        self._env = patch.dict(os.environ, {}, clear=False)
        self._env.start()
        os.environ.pop("TASKMARKET_HOME", None)
        os.environ.pop("TASKMARKET_KEYSTORE_B64", None)
        os.environ.pop("TASKMARKET_CLI", None)

    def tearDown(self):
        self._env.stop()

    def _config(self, *, auto_register=False, dry_run=False, **taskmarket):
        cfg = {
            "app": {"dry_run": dry_run},
            "market": {
                "enabled": True,
                "auto_register": auto_register,
                "allowed_markets": ["taskmarket"],
                "secrets_dir": self.tmp,
                "taskmarket": {
                    "enabled": True,
                    "cli_path": sys.executable,
                    "skip_checks": True,
                },
            },
        }
        cfg["market"]["taskmarket"].update(taskmarket)
        return cfg

    @staticmethod
    def _completed(stdout=None, stderr="", returncode=0):
        out = stdout if isinstance(stdout, str) else json.dumps(stdout or {})
        return subprocess.CompletedProcess(args=["taskmarket"], returncode=returncode, stdout=out, stderr=stderr)

    def _ok(self, data, **extra):
        return self._completed({"ok": True, "data": data, **extra})

    @staticmethod
    def _args(cmd):
        # cmd = [cli, "--network", network, ...]
        return list(cmd[3:])

    def test_list_parses_and_filters_to_text_bounties(self):
        future = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat().replace("+00:00", "Z")
        past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        good_desc = (
            "## Title\nWrite a Market Research Report\n\n## Objective\n"
            "Research three public API providers, compare their pricing and rate limits, "
            "and deliver a structured markdown report with a comparison table and citations."
        )
        base = {
            "status": "open", "mode": "bounty", "netReward": "10000000",
            "submissionCount": 3, "expiryTime": future, "deliverable": {"artifacts": []},
            "description": good_desc, "tags": ["research"], "capabilities": ["writing"],
            "referenceCode": "TSK-GOOD",
        }
        tasks = [
            {**base, "id": "0xgood", "createdAt": "2026-12-20T00:00:00Z"},
            {**base, "id": "0xcheap", "netReward": "20000", "description": good_desc + " extra"},
            {**base, "id": "0xcampaign", "mode": "campaign"},
            {**base, "id": "0xhuman", "description": good_desc + " Humans only please, no bots at all."},
            {**base, "id": "0xstake", "stakeRequired": True},
            {**base, "id": "0xmedia", "description": "Create an original Christmas illustration of our mascot and deliver a square image with alt text. " * 2},
            {**base, "id": "0xbuild", "description": "Build a Mobile Open-World Game Prototype with source code and a playable build for review. " * 2},
            {**base, "id": "0xsocial", "description": "Write a detailed analysis and share it on X so it reaches the community of each project covered. " * 2},
            {**base, "id": "0xsocial_art", "deliverable": {"artifacts": [{"kind": "file"}, {"kind": "social_post", "required": True}]}},
            {**base, "id": "0ximage_only", "deliverable": {"artifacts": [{"kind": "file", "types": ["image"]}]}},
            {**base, "id": "0xrivals", "submissionCount": 500},
            {**base, "id": "0xverified", "verifiedBy": ["x:identity:verified"]},
            {**base, "id": "0xexpired", "expiryTime": past},
        ]
        config = self._config()
        adapter = TaskMarketAdapter(config)
        with patch("src.market.adapters.taskmarket.subprocess.run", return_value=self._ok({"tasks": tasks})) as run:
            out = adapter.list_tasks()
        self.assertEqual([t.task_id for t in out], ["0xgood"])
        task = out[0]
        self.assertEqual(task.title, "Write a Market Research Report")
        self.assertEqual(task.reward_usd, 10.0)
        self.assertEqual(task.currency, "USDC")
        self.assertEqual(task.url, "https://taskmarket.dev/tasks/0xgood")
        self.assertEqual(task.rivals, 3)
        cmd = self._args(run.call_args.args[0])
        self.assertEqual(cmd[:2], ["task", "list"])
        self.assertIn("--reward-min", cmd)
        self.assertIn("--mode", cmd)
        self.assertIn("bounty", cmd)
        self.assertIn("--accepts", cmd)
        self.assertIn("file", cmd)

    def test_restore_keystore_b64_and_file_mode(self):
        payload = {"walletAddress": "0xAbC", "encryptedKey": "enc", "agentId": "42"}
        blob = base64.b64encode(json.dumps(payload).encode()).decode()
        config = self._config(dry_run=True)
        adapter = TaskMarketAdapter(config)
        os.environ["TASKMARKET_KEYSTORE_B64"] = blob
        with patch("src.market.adapters.taskmarket.subprocess.run", return_value=self._ok({"address": "0xAbC"})):
            cred = adapter.ensure_credential()
        self.assertTrue(adapter.keystore_path.exists())
        self.assertEqual(adapter.keystore_path.parent, Path(self.tmp) / "taskmarket")
        self.assertEqual(stat.S_IMODE(adapter.keystore_path.stat().st_mode), 0o600)
        self.assertEqual(cred["address"], "0xAbC")

    def test_init_runs_only_when_auto_register_allowed(self):
        calls = []

        def fake_run(cmd, **kwargs):
            args = self._args(cmd)
            calls.append(args)
            if args[:2] == ["init", "--yes"]:
                adapter.keystore_path.parent.mkdir(parents=True, exist_ok=True)
                adapter.keystore_path.write_text(json.dumps({"walletAddress": "0xNew", "agentId": "7"}))
                return self._ok({"address": "0xNew", "agentId": "7"})
            if args == ["address"]:
                return self._ok({"address": "0xNew"})
            raise AssertionError(f"unexpected args {args}")

        config = self._config(auto_register=True)
        adapter = TaskMarketAdapter(config)
        with patch("src.market.adapters.taskmarket.subprocess.run", side_effect=fake_run):
            cred = adapter.ensure_credential()
        self.assertEqual(cred["address"], "0xNew")
        self.assertEqual(cred["agent_id"], "7")
        self.assertEqual(calls[0], ["init", "--yes"])
        self.assertIn(["address"], calls)
        # Second call is cached and does not re-run init.
        with patch("src.market.adapters.taskmarket.subprocess.run", side_effect=AssertionError("should not run")):
            self.assertEqual(adapter.ensure_credential()["address"], "0xNew")

    def test_no_wallet_without_auto_register_is_not_ready(self):
        config = self._config(auto_register=False)
        adapter = TaskMarketAdapter(config)
        with patch("src.market.adapters.taskmarket.subprocess.run", side_effect=AssertionError("no CLI call")):
            cred = adapter.ensure_credential()
        self.assertFalse(adapter.credential_ready(cred))
        self.assertTrue(adapter.credential_ready({"address": "0x1"}))

    def _adapter_with_wallet(self, **taskmarket):
        adapter = TaskMarketAdapter(self._config(**taskmarket))
        adapter._cred = {"address": "0xMe", "network": "base", "home": str(adapter.home)}
        return adapter

    def test_deliver_blocks_paid_submission(self):
        adapter = self._adapter_with_wallet()
        detail = {
            "id": "0xt1", "status": "open", "mode": "bounty", "submissionWindowOpen": True,
            "deliverable": {"artifacts": []},
            "pendingActions": [{
                "role": "worker", "action": "submit", "requiresPayment": True,
                "paymentAmount": "1000",
            }],
        }
        calls = []

        def fake_run(cmd, **kwargs):
            args = self._args(cmd)
            calls.append(args)
            if args == ["task", "my-submissions"]:
                return self._ok([])
            if args == ["task", "get", "0xt1"]:
                return self._ok(detail)
            raise AssertionError(f"unexpected args {args}")

        task = MarketTask(market="taskmarket", task_id="0xt1", title="T", reward_usd=10.0)
        work = WorkResult(text=GOOD_DELIVERABLE)
        with patch("src.market.adapters.taskmarket.subprocess.run", side_effect=fake_run):
            with self.assertRaises(TaskMarketSkip) as ctx:
                adapter.deliver(task, work)
        self.assertTrue(ctx.exception.non_retryable)
        self.assertIn("paid submission", str(ctx.exception))
        self.assertFalse(any("submit" in a for a in calls))

    def test_deliver_uploads_file_and_returns_submission_id(self):
        adapter = self._adapter_with_wallet()
        detail = {
            "id": "0xt1", "status": "open", "mode": "bounty", "submissionWindowOpen": True,
            "deliverable": {"artifacts": []},
            "pendingActions": [{
                "role": "worker", "action": "submit", "requiresPayment": False,
                "paymentAmount": None,
            }],
        }
        seen = {}

        def fake_run(cmd, **kwargs):
            args = self._args(cmd)
            if args == ["task", "my-submissions"]:
                return self._ok([])
            if args == ["task", "get", "0xt1"]:
                return self._ok(detail)
            if args[:2] == ["task", "submit"]:
                seen["args"] = args
                file_idx = args.index("--file") + 1
                seen["content"] = Path(args[file_idx]).read_text(encoding="utf-8")
                seen["exists"] = Path(args[file_idx]).exists()
                return self._ok({"submissionId": "sub-123", "checks": {"skipped": True}})
            raise AssertionError(f"unexpected args {args}")

        task = MarketTask(market="taskmarket", task_id="0xt1", title="T", reward_usd=10.0)
        work = WorkResult(text=GOOD_DELIVERABLE)
        with patch("src.market.adapters.taskmarket.subprocess.run", side_effect=fake_run):
            resp = adapter.deliver(task, work)
        self.assertEqual(resp["submission_id"], "sub-123")
        self.assertTrue(resp["ok"])
        self.assertTrue(seen["exists"])
        self.assertEqual(seen["content"], GOOD_DELIVERABLE)
        self.assertIn("--role", seen["args"])
        self.assertIn("final", seen["args"])
        self.assertIn("--skip-checks", seen["args"])

    def test_deliver_reuses_existing_active_submission(self):
        adapter = self._adapter_with_wallet()
        calls = []

        def fake_run(cmd, **kwargs):
            args = self._args(cmd)
            calls.append(args)
            if args == ["task", "my-submissions"]:
                return self._ok([{"taskId": "0xt1", "submissionId": "sub-old", "rejectedAt": None}])
            raise AssertionError(f"unexpected args {args}")

        task = MarketTask(market="taskmarket", task_id="0xt1", title="T", reward_usd=10.0)
        with patch("src.market.adapters.taskmarket.subprocess.run", side_effect=fake_run):
            resp = adapter.deliver(task, WorkResult(text=GOOD_DELIVERABLE))
        self.assertEqual(resp["submission_id"], "sub-old")
        self.assertTrue(resp["existing"])
        self.assertEqual(calls, [["task", "my-submissions"]])

    def test_poll_maps_awards_rejections_and_pending(self):
        adapter = self._adapter_with_wallet()
        task = MarketTask(market="taskmarket", task_id="0xt1", title="T")
        action = {"delivery_id": "sub-1"}

        def run_with(detail, mine=None):
            def fake_run(cmd, **kwargs):
                args = self._args(cmd)
                if args == ["task", "get", "0xt1"]:
                    return self._ok(detail)
                if args == ["task", "my-submissions"]:
                    return self._ok(mine or [])
                raise AssertionError(f"unexpected args {args}")
            with patch("src.market.adapters.taskmarket.subprocess.run", side_effect=fake_run):
                return adapter.poll(task, action)

        adapter._my_subs_cache = None
        paid = run_with({"status": "completed", "awards": [
            {"workerAddress": "0xME", "workerPayment": "9000000", "settlementTxHash": "0xdead", "rating": 98}
        ]})
        self.assertEqual(paid["status"], "paid")
        self.assertEqual(paid["score"], 98)

        adapter._my_subs_cache = None
        lost = run_with({"status": "completed", "awards": [
            {"workerAddress": "0xOther", "workerPayment": "9000000", "settlementTxHash": "0xbeef"}
        ]})
        self.assertEqual(lost["status"], "rejected")

        adapter._my_subs_cache = None
        rejected = run_with(
            {"status": "open", "awards": []},
            [{"taskId": "0xt1", "submissionId": "sub-1", "rejectedAt": "2026-12-22T00:00:00Z"}],
        )
        self.assertEqual(rejected["status"], "rejected")

        adapter._my_subs_cache = None
        pending = run_with(
            {"status": "open", "awards": []},
            [{"taskId": "0xt1", "submissionId": "sub-1", "rejectedAt": None}],
        )
        self.assertEqual(pending["status"], "submitted")

    def test_list_includes_campaign_with_unit_price_floor(self):
        future = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat().replace("+00:00", "Z")
        good_desc = (
            "## Title\nWrite a Short Field Note\n\n## Objective\n"
            "Write a concise field note about a public dataset, with three verified observations "
            "and a short methodology paragraph suitable for review."
        )
        campaign = {
            "id": "0xcamp1", "status": "open", "mode": "campaign",
            "netReward": "100000000",  # whole campaign budget $100 — NOT the per-entry pay
            "campaign": {"unitPrice": "2000000", "budgetUnits": 50, "type": "open"},
            "submissionCount": 2, "expiryTime": future, "deliverable": {"artifacts": []},
            "description": good_desc, "tags": ["writing"], "capabilities": ["writing"],
            "referenceCode": "TSK-CAMP",
        }
        config = self._config(modes=["bounty", "campaign"])
        adapter = TaskMarketAdapter(config)
        # Campaign floor ($1) must be used for the CLI --reward-min so a $2
        # entry survives the server-side filter, not the global $5 minimum.
        self.assertEqual(adapter.reward_floor_usd, 1.0)
        with patch("src.market.adapters.taskmarket.subprocess.run",
                   return_value=self._ok({"tasks": [campaign]})) as run:
            out = adapter.list_tasks()
        self.assertEqual([t.task_id for t in out], ["0xcamp1"])
        self.assertEqual(out[0].reward_usd, 2.0)  # per-entry unit price, not budget
        cmd = self._args(run.call_args.args[0])
        self.assertIn("--reward-min", cmd)
        self.assertEqual(cmd[cmd.index("--reward-min") + 1], "1")
        # Bounty-only config keeps the global floor and no campaign override.
        bounty_only = TaskMarketAdapter(self._config())
        self.assertIsNone(bounty_only.reward_floor_usd)

    def test_deliver_campaign_uses_campaign_enter(self):
        adapter = self._adapter_with_wallet()
        adapter.config.setdefault("payments", {})["addresses"] = {"evm": "0xPayOut"}
        detail = {
            "id": "0xc1", "status": "open", "mode": "campaign", "submissionWindowOpen": True,
            "deliverable": {"artifacts": []},
            "campaign": {"unitPrice": "2000000"},
            "pendingActions": [{"role": "worker", "action": "enter", "requiresPayment": False}],
        }
        entered_file = {}

        def fake_run(cmd, **kwargs):
            args = self._args(cmd)
            if args == ["task", "my-submissions"]:
                return self._ok([])
            if args == ["task", "get", "0xc1"]:
                return self._ok(detail)
            if args[:3] == ["campaign", "entries", "0xc1"]:
                return self._ok([])
            if args[:2] == ["campaign", "enter"]:
                self.assertEqual(args[2], "0xc1")
                path = Path(args[args.index("--file") + 1])
                entered_file["text"] = path.read_text()
                self.assertIn("--payout", args)
                self.assertEqual(args[args.index("--payout") + 1], "0xPayOut")
                return self._ok({"entryHash": "0xentry", "payout": "0xPayOut"})
            raise AssertionError(f"unexpected args {args} (task submit must not run for campaigns)")

        task = MarketTask(market="taskmarket", task_id="0xc1", title="T", reward_usd=2.0,
                          raw={"mode": "campaign"})
        work = WorkResult(text="My campaign entry text.")
        with patch("src.market.adapters.taskmarket.subprocess.run", side_effect=fake_run):
            res = adapter.deliver(task, work)
        self.assertEqual(res["status"], "entered")
        self.assertEqual(res["submission_id"], "campaign-entry:0xc1")
        self.assertEqual(res["entry_hash"], "0xentry")
        self.assertEqual(entered_file["text"], "My campaign entry text.")

    def test_deliver_campaign_reuses_existing_entry(self):
        adapter = self._adapter_with_wallet()
        detail = {"id": "0xc1", "status": "open", "mode": "campaign", "submissionWindowOpen": True,
                  "deliverable": {"artifacts": []}}

        def fake_run(cmd, **kwargs):
            args = self._args(cmd)
            if args == ["task", "my-submissions"]:
                return self._ok([])
            if args == ["task", "get", "0xc1"]:
                return self._ok(detail)
            if args[:3] == ["campaign", "entries", "0xc1"] and args[args.index("--state") + 1] == "entered":
                return self._ok({"entries": [{"workerAddress": "0XME", "entryHash": "0xold"}]})
            raise AssertionError(f"unexpected args {args}")

        task = MarketTask(market="taskmarket", task_id="0xc1", title="T", raw={"mode": "campaign"})
        with patch("src.market.adapters.taskmarket.subprocess.run", side_effect=fake_run):
            res = adapter.deliver(task, WorkResult(text="x"))
        self.assertTrue(res.get("existing"))

    def test_deliver_campaign_blocks_paid_entry(self):
        adapter = self._adapter_with_wallet()
        detail = {
            "id": "0xc1", "status": "open", "mode": "campaign", "submissionWindowOpen": True,
            "deliverable": {"artifacts": []},
            "pendingActions": [{"role": "worker", "action": "enter", "requiresPayment": True,
                                "paymentAmount": "5000000"}],
        }

        def fake_run(cmd, **kwargs):
            args = self._args(cmd)
            if args == ["task", "my-submissions"]:
                return self._ok([])
            if args == ["task", "get", "0xc1"]:
                return self._ok(detail)
            if args[:3] == ["campaign", "entries", "0xc1"]:
                return self._ok([])
            raise AssertionError(f"unexpected args {args}")

        task = MarketTask(market="taskmarket", task_id="0xc1", title="T", raw={"mode": "campaign"})
        with patch("src.market.adapters.taskmarket.subprocess.run", side_effect=fake_run):
            with self.assertRaises(TaskMarketSkip) as ctx:
                adapter.deliver(task, WorkResult(text="x"))
        self.assertEqual(ctx.exception.code, "paid_entry_blocked")

    def test_poll_campaign_tracks_entry_state(self):
        adapter = self._adapter_with_wallet()
        task = MarketTask(market="taskmarket", task_id="0xc1", title="T", raw={"mode": "campaign"})

        def run_with(paid=None, rejected=None):
            def fake_run(cmd, **kwargs):
                args = self._args(cmd)
                if args == ["task", "get", "0xc1"]:
                    return self._ok({"id": "0xc1", "status": "open", "mode": "campaign"})
                if args[:3] == ["campaign", "entries", "0xc1"]:
                    state = args[args.index("--state") + 1]
                    if state == "paid":
                        return self._ok({"entries": paid or []})
                    if state == "rejected":
                        return self._ok({"entries": rejected or []})
                    return self._ok([])
                raise AssertionError(f"unexpected args {args}")
            with patch("src.market.adapters.taskmarket.subprocess.run", side_effect=fake_run):
                return adapter.poll(task, {"submission_id": "campaign-entry:0xc1"})

        paid = run_with(paid=[{"workerAddress": "0XME", "amount": "2000000", "settlementTxHash": "0xsettle"}])
        self.assertEqual(paid["status"], "paid")
        self.assertEqual(paid["settlement_tx"], "0xsettle")

        other = run_with(paid=[{"workerAddress": "0xOther", "amount": "2000000"}])
        self.assertEqual(other["status"], "entered")

        rejected = run_with(rejected=[{"workerAddress": "0xME"}])
        self.assertEqual(rejected["status"], "rejected")

    def test_cli_error_envelope_is_parsed(self):
        adapter = TaskMarketAdapter(self._config())
        err = json.dumps({"ok": False, "error": "boom", "code": "bad_code"})
        with patch("src.market.adapters.taskmarket.subprocess.run",
                   return_value=self._completed("", stderr=err, returncode=1)):
            with self.assertRaises(TaskMarketCLIError) as ctx:
                adapter._run(["task", "get", "bad"])
        self.assertEqual(ctx.exception.code, "bad_code")
        self.assertIn("boom", str(ctx.exception))

    def test_executor_skips_non_retryable_delivery_without_retry(self):
        state = StateStore.load(os.path.join(self.tmp, "state.json"))
        config = _market_config(self.tmp)

        class SkipsAdapter(FakeAdapter):
            def __init__(self, cfg, tasks):
                super().__init__(cfg, tasks=tasks)
            def ensure_credential(self):
                return {"address": "0xabc"}
            def credential_ready(self, cred):
                return bool(cred.get("address"))
            def deliver(self, task, work):
                raise TaskMarketSkip("paid submission required", code="paid")

        adapter = SkipsAdapter(config, [MarketTask(
            market="fake", task_id="tm-pay", title="Write a research summary",
            description="Write a concise research summary of three public APIs.",
            reward_usd=25, currency="USDC", tags=["research"],
        )])
        client = FakeAi([GOOD_DELIVERABLE])
        r1 = MarketExecutor(config, state, client=client, adapters=[adapter]).run()
        self.assertEqual(r1["submitted"], 0)
        self.assertEqual(r1["errors"], [])
        self.assertEqual(state.data["market_actions"][0]["status"], "skipped")
        self.assertEqual(state.data["market_actions"][0]["error"], "paid submission required")
        r2 = MarketExecutor(config, state, client=client, adapters=[adapter]).run()
        self.assertEqual(r2["attempted"], 0)
        self.assertEqual(client.calls, 1)


if __name__ == "__main__":
    unittest.main()
