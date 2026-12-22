import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.collectors.agentics import collect_agentics_jobs
from src.collectors.taskmarket import collect_taskmarket_tasks
from src.core.config import load_config
from src.core.http import HttpResponse
from src.market.adapters import AgentMeshAdapter, BotBourseAdapter
from src.market.base import MarketAdapter
from src.market.credentials import load_credential, save_credential
from src.market.executor import MarketExecutor, rank_candidates
from src.market.models import MarketTask, WorkResult
from src.market.registry import build_adapters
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


if __name__ == "__main__":
    unittest.main()
