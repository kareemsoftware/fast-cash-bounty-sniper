import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from src.ai.client import AiClient, ProviderTarget
from src.auto.runner import monitor_pending_prs
from src.core.config import load_config
from src.core.models import Opportunity
from src.core.score import score_opportunity
from src.market.settlement import _payout_confirmed_message, poll_market_settlements
from src.storage.state import StateStore


class _Resp:
    def __init__(self, data):
        self.data = data


class _Store:
    def __init__(self, data):
        self.data = data


def _state(data):
    path = Path(tempfile.mkdtemp()) / "state.json"
    state = StateStore(path)
    state.data = data
    return state


class AiTimeoutCapTests(unittest.TestCase):
    def test_nvidia_gets_capped_timeout_so_fallback_can_answer(self):
        targets = [
            ProviderTarget(name="nvidia", base_url="https://nvidia.test/v1", model="m", api_key="k"),
            ProviderTarget(name="kilo", base_url="https://kilo.test/v1", model="m", api_key="anonymous"),
        ]
        client = AiClient(targets, timeout=240)
        calls = []

        def fake_post(url, **kwargs):
            calls.append(kwargs.get("timeout"))
            if len(calls) == 1:
                raise RuntimeError("read operation timed out")
            return _Resp({"choices": [{"message": {"content": "ok"}}]})

        with patch("src.ai.client.http_post_json", side_effect=fake_post):
            reply = client.chat([{"role": "user", "content": "hi"}], deadline=time.monotonic() + 300)
        self.assertEqual(reply.provider, "kilo")
        self.assertEqual(calls[0], 70)   # NVIDIA capped early
        self.assertEqual(calls[1], 180)  # Kilo gets the headroom


class ConfigDefaultsTests(unittest.TestCase):
    def test_throughput_and_reward_defaults(self):
        cfg = load_config("config/config.example.toml")
        self.assertEqual(cfg["auto"]["max_open_prs"], 6)
        self.assertEqual(cfg["auto"]["max_claims_per_day"], 6)
        self.assertEqual(cfg["profile"]["preferred_bounty_max_usd"], 200)


class RewardPreferenceTests(unittest.TestCase):
    def _op(self, amount):
        return Opportunity(
            id=f"github:a/b#{int(amount)}",
            source="github_search",
            title="Fix config parser edge case",
            url="https://github.com/a/b/issues/1",
            repo="a/b",
            issue_number=1,
            labels=["bounty", "$%d" % amount, "bug"],
            bounty_amount_usd=amount,
            updated_at="2026-12-23T00:00:00Z",
        )

    def test_higher_value_bounty_in_sweet_spot_gets_bonus(self):
        cfg = load_config("config/config.example.toml")
        big = score_opportunity(self._op(120), cfg)
        small = score_opportunity(self._op(18), cfg)
        self.assertEqual(big.score_breakdown.cash_speed, 30)
        self.assertIn("Higher-value bounty", " ".join(big.why_now))
        self.assertGreater(big.score, small.score)

    def test_band_now_reaches_200(self):
        cfg = load_config("config/config.example.toml")
        op = score_opportunity(self._op(180), cfg)
        self.assertEqual(op.score_breakdown.cash_speed, 30)
        self.assertIn("Sweet-spot", " ".join(op.why_now))


class InstantPayoutAlertTests(unittest.TestCase):
    def test_merge_alert_has_amount_issue_link_and_payout_status(self):
        cfg = load_config("config/config.example.toml")
        cfg["github"]["write_token"] = "ghp_test"
        state = _state({
            "auto_actions": [{
                "id": "github:acme/tool#5",
                "status": "submitted",
                "repo": "acme/tool",
                "number": 5,
                "title": "Fix parser crash",
                "url": "https://github.com/acme/tool/issues/5",
                "pr_url": "https://github.com/acme/tool/pull/6",
                "bounty_amount_usd": 120,
                "source": "jobbi:issuehunt",
            }]
        })
        with (
            patch("src.auto.runner.gh.get_pull", return_value={"merged": True, "merged_at": "2026-12-23T00:00:00Z"}),
            patch("src.auto.runner.gh.comment_on_issue", return_value={}) as comment,
            patch("src.auto.runner.format_payout_line", return_value="Pay: 0xabc"),
            patch("src.auto.runner.record_outcome"),
            patch("src.auto.runner.send_telegram_text", return_value=True) as notify,
        ):
            res = monitor_pending_prs(cfg, state)
        self.assertEqual(res["merged"], 1)
        self.assertEqual(comment.call_count, 1)
        text = notify.call_args[0][1]
        self.assertIn("$120", text)
        self.assertIn("https://github.com/acme/tool/issues/5", text)
        self.assertIn("https://github.com/acme/tool/pull/6", text)
        self.assertIn("requested in the issue thread", text)

    def test_payout_confirmed_message_includes_task_url(self):
        msg = _payout_confirmed_message(
            {"reward": 5, "reward_unit": "usd", "title": "Do the task", "url": "https://market.dev/tasks/9"},
            "taskmarket",
        )
        self.assertIn("https://market.dev/tasks/9", msg)
        self.assertIn("Market cash payout confirmed", msg)

    def test_accepted_delivery_alert_has_reward_and_url(self):
        cfg = load_config("config/config.example.toml")
        state = _state({
            "market_actions": [{
                "id": "taskmarket:9",
                "market": "taskmarket",
                "task_id": "9",
                "title": "Do the task",
                "url": "https://market.dev/tasks/9",
                "reward": 5,
                "reward_unit": "usd",
                "status": "submitted",
            }]
        })

        class FakeAdapter:
            slug = "taskmarket"

            def poll(self, task, action):
                return {"status": "accepted"}

            def ledger(self):
                return []

        with (
            patch("src.market.settlement.build_adapters", return_value=[FakeAdapter()]),
            patch("src.market.settlement.send_telegram_text", return_value=True) as notify,
        ):
            res = poll_market_settlements(cfg, state)
        self.assertEqual(res["accepted"], 1)
        text = notify.call_args[0][1]
        self.assertIn("5 usd", text)
        self.assertIn("https://market.dev/tasks/9", text)


EXTRA_SOL = "9E82K2kfMSuJ6jD9jCpbc6GxvPMFkYuCbpoVe6B8WgJE"


class ExtraSolanaAddressTests(unittest.TestCase):
    def test_extra_address_kept_next_to_primary_in_payout_block(self):
        from src.payments.wallet import format_payout_line, get_payment_addresses, is_valid_rail_address

        cfg = load_config("config/config.example.toml")
        self.assertTrue(is_valid_rail_address("sol", EXTRA_SOL))
        addresses = get_payment_addresses(cfg)
        self.assertEqual(addresses.get("sol"), "EajUGksk88WdzqhWrswBWcvaavzA6tNJxqC94CuWFPSB")
        self.assertEqual(addresses.get("sol_extra"), EXTRA_SOL)
        block = format_payout_line(cfg)
        self.assertIn(addresses["sol"], block)
        self.assertIn(EXTRA_SOL, block)
        sol_only = format_payout_line(cfg, rails={"sol"})
        self.assertIn(addresses["sol"], sol_only)
        self.assertIn(EXTRA_SOL, sol_only)
        self.assertNotIn("EVM —", sol_only)

    def test_extra_solana_deposit_is_detected(self):
        from src.payments.wallet import check_payments

        cfg = load_config("config/config.example.toml")
        cfg["payments"]["monitor_networks"] = ["solana"]
        old_sol = "EajUGksk88WdzqhWrswBWcvaavzA6tNJxqC94CuWFPSB"
        state = _state({
            "payments": {
                "0x336B69ce5708b83c388F9d41F1D2fA8CEB409551": {"eth": 0.0, "usdc": 0.0},
                EXTRA_SOL: {"networks": {"solana": {"SOL": 0.0}}},
            }
        })

        def fake_sol(address):
            return {"SOL": 3.0} if address == EXTRA_SOL else {"SOL": 0.0}

        with (
            patch("src.payments.wallet.get_solana_balances", side_effect=fake_sol),
            patch("src.payments.wallet._notify", return_value=True),
        ):
            res = check_payments(cfg, state)
        self.assertTrue(res["checked"])
        msgs = " ".join(res["new_payments"])
        self.assertIn("+3.000000 SOL", msgs)
        receipt = res["confirmed_payments"][0]
        self.assertEqual(receipt["address"], EXTRA_SOL)
        self.assertNotIn(old_sol, msgs)


if __name__ == "__main__":
    unittest.main()
