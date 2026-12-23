import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.ai.client import AiClient, ProviderTarget
from src.auto.coder import EditPlan
from src.auto.review import _normalize_verdict, review_plan
from src.auto.runner import (
    _detect_payout_rails,
    _find_existing_claim,
    _precheck_issue_claim,
    _validate_markdown_links,
    _validate_pr_body_accuracy,
    run_automation,
)
from src.core.config import load_config
from src.core.http import HttpResponse
from src.core.models import Opportunity
from src.market.executor import _already_acted
from src.market.models import MarketTask
from src.market.work import validate_deliverable
from src.payments.wallet import (
    _sol_rpc,
    check_payments,
    format_payout_line,
    get_payment_addresses,
    get_primary_payment_address,
)
from src.storage.state import StateStore


GOOD_DELIVERABLE = (
    "## Findings\n\n"
    "This report verifies the public endpoints against their documentation and records the "
    "observed responses in a reproducible way for the client. Each check lists the request URL, "
    "the exact response fragment, and a verdict of MATCH or DIVERGES with an explanation "
    "of the evidence gathered during the verification run. No secrets are included."
)


class MultiRailPaymentTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config("config/config.example.toml")
        self.wallet = self.cfg["payments"]["wallet_address"]
        self.addresses = self.cfg["payments"]["addresses"]

    def test_all_rails_configured(self):
        self.assertTrue(self.wallet.startswith("0x"))
        self.assertEqual(len(self.wallet), 42)
        self.assertTrue(self.addresses["tron"].startswith("T"))
        self.assertTrue(self.addresses["btc"].startswith("bc1q"))
        self.assertTrue(self.addresses["sol"])
        self.assertTrue(self.addresses["evm"])

    def test_payout_block_lists_primary_rails_and_usdt(self):
        line = format_payout_line(self.cfg)
        for key in ("evm", "tron", "sol", "btc", "ltc", "doge"):
            self.assertIn(self.addresses[key], line)
        self.assertIn("USDT-TRC20", line)
        self.assertIn("USDT / USDC", line)
        self.assertIn("Payout address", line)

    def test_payout_line_filters_requested_rail(self):
        line = format_payout_line(self.cfg, rails={"usdt-trc20"})
        self.assertIn(self.addresses["tron"], line)
        self.assertNotIn(self.addresses["evm"], line)
        self.assertNotIn(self.addresses["sol"], line)
        usdt = format_payout_line(self.cfg, rails={"usdt"})
        self.assertIn(self.addresses["evm"], usdt)
        self.assertIn(self.addresses["tron"], usdt)
        self.assertIn(self.addresses["sol"], usdt)
        btc = format_payout_line(self.cfg, rails={"btc"})
        self.assertIn(self.addresses["btc"], btc)
        self.assertNotIn(self.addresses["evm"], btc)

    def test_non_crypto_platform_omits_crypto_address(self):
        self.assertEqual(format_payout_line(self.cfg, rails=set()), "")
        self.assertEqual(_detect_payout_rails("Payouts are sent via GitHub Sponsors only."), set())
        rails = _detect_payout_rails("Bounty paid in USDT on TRC20 after merge.")
        self.assertEqual(rails, {"usdt-trc20"})
        self.assertIn(self.addresses["tron"], format_payout_line(self.cfg, rails=rails))
        self.assertNotIn(self.addresses["evm"], format_payout_line(self.cfg, rails=rails))

    def test_technical_coin_mentions_do_not_select_payout_rail(self):
        self.assertIsNone(_detect_payout_rails("Implement Solana wallet support for the CLI."))
        self.assertIsNone(_detect_payout_rails("Add ETH balance parsing to the indexer."))
        self.assertEqual(_detect_payout_rails("We pay out via BTC Lightning only."), set())
        self.assertEqual(_detect_payout_rails("Payouts via PayPal, no crypto."), set())
        rails = _detect_payout_rails("Bounty: 50 USDC paid on Base.")
        self.assertIn("usdc", rails)
        self.assertIn("evm", rails)
        self.assertIn(self.addresses["evm"], format_payout_line(self.cfg, rails=rails))

    def test_usdt_on_base_selects_evm_only(self):
        rails = _detect_payout_rails("Bounty paid in USDT on Base.")
        self.assertIn("usdt-erc20", rails)
        self.assertNotIn("usdt", rails)
        line = format_payout_line(self.cfg, rails=rails)
        self.assertIn(self.addresses["evm"], line)
        self.assertNotIn(self.addresses["tron"], line)
        self.assertNotIn(self.addresses["sol"], line)

    def test_generic_crypto_rail_returns_all_primary_addresses(self):
        line = format_payout_line(self.cfg, rails={"crypto"})
        for key in ("evm", "tron", "sol", "btc", "ltc", "doge"):
            self.assertIn(self.addresses[key], line)

    def test_legacy_wallet_address_only_config_controls_evm_rail(self):
        custom = "0x000000000000000000000000000000000000dEaD"
        path = Path(tempfile.mkdtemp()) / "legacy.toml"
        path.write_text(f'[payments]\nwallet_address = "{custom}"\n', encoding="utf-8")
        cfg = load_config(str(path))
        self.assertEqual(get_payment_addresses(cfg)["evm"], custom)
        self.assertEqual(get_primary_payment_address(cfg), custom)
        self.assertIn(custom, format_payout_line(cfg, rails={"evm"}))

    def test_invalid_rail_address_is_not_published(self):
        self.cfg["payments"]["addresses"]["tron"] = "not-a-tron-address"
        addrs = get_payment_addresses(self.cfg)
        self.assertNotIn("tron", addrs)
        self.assertNotIn("not-a-tron-address", format_payout_line(self.cfg))

    def test_solana_monitor_uses_non_browser_ua_and_records_sol_address(self):
        rpc_resp = HttpResponse(status=200, data={"jsonrpc": "2.0", "result": {"value": 0}}, headers={}, url="u")
        with patch("src.payments.wallet.http_post_json", return_value=rpc_resp) as post:
            _sol_rpc("https://api.mainnet-beta.solana.com", "getBalance", ["addr"])
        self.assertEqual(post.call_args.kwargs["headers"]["User-Agent"], "bounty-sniper/1.0")
        self.cfg["payments"]["monitor_networks"] = ["solana"]
        state = StateStore(path=Path(tempfile.mkdtemp()) / "state.json")
        state.data["payments"] = {self.wallet: {"networks": {"solana": {"SOL": 0.0, "USDT": 0.0}}, "history": []}}
        with (
            patch("src.payments.wallet.get_solana_balances", return_value={"SOL": 0.0, "USDT": 12.5, "USDC": 0.0}),
            patch("src.payments.wallet._notify"),
        ):
            res = check_payments(self.cfg, state)
        self.assertTrue(res["checked"])
        self.assertTrue(any("+12.50 USDT on solana" in m for m in res["new_payments"]))
        hist = state.data["payments"][self.wallet]["history"]
        self.assertEqual(hist[-1]["address"], self.addresses["sol"])

    def test_usdt_contracts_cover_all_monitored_evm_chains(self):
        from src.payments.wallet import EVM_CHAINS, USDT_CONTRACTS

        self.assertEqual(set(USDT_CONTRACTS), set(EVM_CHAINS))
        self.assertEqual(
            USDT_CONTRACTS["base"]["address"].lower(),
            "0xfde4c96c8593536e31f229ea8f37b2ada2699bb2",
        )
        self.assertEqual(
            USDT_CONTRACTS["avalanche"]["address"].lower(),
            "0x9702230a8ea53601f5cd2dc00fdbc13d4df4a8c7",
        )
        self.assertEqual(USDT_CONTRACTS["base"]["decimals"], 6)
        self.assertEqual(USDT_CONTRACTS["avalanche"]["decimals"], 6)

    def test_partial_rpc_failure_preserves_last_known_balance(self):
        self.cfg["payments"]["monitor_networks"] = ["ethereum"]
        state = StateStore(path=Path(tempfile.mkdtemp()) / "state.json")
        state.data["payments"] = {
            self.wallet: {
                "networks": {"ethereum": {"ETH": 1.0, "USDC": 2.0, "USDT": 3.0}},
                "history": [],
            }
        }
        with (
            patch("src.payments.wallet.get_eth_balance", return_value=1.0),
            patch("src.payments.wallet.get_usdc_balance", side_effect=RuntimeError("rpc down")),
            patch("src.payments.wallet.get_usdt_balance", return_value=3.0),
            patch("src.payments.wallet._notify") as notify,
        ):
            res = check_payments(self.cfg, state)
        self.assertEqual(res["new_payments"], [])
        self.assertFalse(notify.called)
        saved = state.data["payments"][self.wallet]["networks"]["ethereum"]
        self.assertEqual(saved["USDC"], 2.0)

    def test_usdt_increase_alerts_and_reconciles_cash_payout(self):
        self.cfg["payments"]["monitor_networks"] = ["ethereum"]
        state = StateStore(path=Path(tempfile.mkdtemp()) / "state.json")
        state.data["payments"] = {
            self.wallet: {
                "eth": 0.0,
                "usdc": 0.0,
                "networks": {"ethereum": {"ETH": 0.0, "USDC": 0.0, "USDT": 0.0}},
                "history": [],
            }
        }
        state.data["expected_payouts"] = [
            {"id": "cash1", "amount_usd": 25.0, "currency": "USDC", "paid_confirmed": False},
            {"id": "cred1", "credits": 50, "currency": "credits", "paid_confirmed": False},
        ]
        with (
            patch("src.payments.wallet.get_eth_balance", return_value=0.0),
            patch("src.payments.wallet.get_usdc_balance", return_value=0.0),
            patch("src.payments.wallet.get_usdt_balance", return_value=25.0),
            patch("src.payments.wallet._notify") as notify,
        ):
            res = check_payments(self.cfg, state)
        self.assertTrue(res["checked"])
        self.assertTrue(any("+25.00 USDT on ethereum" in m for m in res["new_payments"]))
        self.assertEqual(res["reconciled"], ["cash1"])
        payouts = {p["id"]: p for p in state.data["expected_payouts"]}
        self.assertTrue(payouts["cash1"]["paid_confirmed"])
        self.assertEqual(payouts["cash1"]["payment_network"], "ethereum")
        self.assertFalse(payouts["cred1"]["paid_confirmed"])
        self.assertEqual(state.data["payments"][self.wallet]["networks"]["ethereum"]["USDT"], 25.0)
        self.assertTrue(notify.called)

    def test_tron_usdt_increase_monitored(self):
        self.cfg["payments"]["monitor_networks"] = ["tron"]
        state = StateStore(path=Path(tempfile.mkdtemp()) / "state.json")
        state.data["payments"] = {
            self.wallet: {
                "networks": {"tron": {"TRX": 0.0, "USDT": 10.0}},
                "history": [],
            }
        }
        with (
            patch("src.payments.wallet.get_tron_balances", return_value={"TRX": 0.0, "USDT": 25.5}),
            patch("src.payments.wallet._notify"),
        ):
            res = check_payments(self.cfg, state)
        self.assertTrue(res["checked"])
        self.assertTrue(any("+15.50 USDT on tron" in m for m in res["new_payments"]))
        self.assertEqual(state.data["payments"][self.wallet]["networks"]["tron"]["USDT"], 25.5)


class PaymentConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config("config/config.example.toml")
        self.cfg["payments"]["monitor_networks"] = ["ethereum"]
        self.wallet = self.cfg["payments"]["wallet_address"]

    def _state(self):
        state = StateStore(path=Path(tempfile.mkdtemp()) / "payments.json")
        state.data["payments"] = {
            self.wallet: {
                "eth": 0.0,
                "usdc": 0.0,
                "networks": {"ethereum": {"ETH": 0.0, "USDC": 0.0, "USDT": 0.0}},
                "history": [],
            }
        }
        return state

    def test_deposit_creates_confirmed_receipt_and_marks_payout(self):
        state = self._state()
        state.data["expected_payouts"] = [
            {"id": "cash1", "amount_usd": 25.0, "currency": "USDC", "paid_confirmed": False}
        ]
        with (
            patch("src.payments.wallet.get_eth_balance", return_value=0.0),
            patch("src.payments.wallet.get_usdc_balance", return_value=0.0),
            patch("src.payments.wallet.get_usdt_balance", return_value=25.0),
            patch("src.payments.wallet._notify", return_value=True) as notify,
        ):
            res = check_payments(self.cfg, state)
        self.assertEqual(res["reconciled"], ["cash1"])
        receipts = state.data["received_payments"]
        self.assertEqual(len(receipts), 1)
        receipt = receipts[0]
        self.assertEqual(receipt["status"], "confirmed")
        self.assertTrue(receipt["confirmed"])
        self.assertTrue(receipt["notified"])
        self.assertEqual(receipt["asset"], "USDT")
        self.assertAlmostEqual(receipt["amount"], 25.0)
        self.assertEqual(receipt["network"], "ethereum")
        self.assertEqual(receipt["address"], self.wallet)
        self.assertAlmostEqual(receipt["balance_after"], 25.0)
        self.assertEqual(receipt["matched_payouts"], ["cash1"])
        self.assertIn("Payment confirmed", receipt["message"])
        self.assertIn("Confirmed payout(s): cash1", receipt["message"])
        payout = state.data["expected_payouts"][0]
        self.assertTrue(payout["paid_confirmed"])
        self.assertEqual(payout["payment_receipt_id"], receipt["id"])
        self.assertEqual(res["confirmed_payments"][0]["id"], receipt["id"])
        self.assertTrue(any("Payment confirmed" in m for m in res["new_payments"]))
        self.assertEqual(notify.call_args[0][1], "Bounty Sniper: " + receipt["message"])
        hist = state.data["payments"][self.wallet]["history"][-1]
        self.assertEqual(hist["receipt_id"], receipt["id"])
        self.assertTrue(hist["confirmed"])

    def test_native_coin_receipt_confirmed_without_matching_payout(self):
        state = self._state()
        state.data["expected_payouts"] = [
            {"id": "cash1", "amount_usd": 100.0, "currency": "USD", "paid_confirmed": False}
        ]
        with (
            patch("src.payments.wallet.get_eth_balance", return_value=0.5),
            patch("src.payments.wallet.get_usdc_balance", return_value=0.0),
            patch("src.payments.wallet.get_usdt_balance", return_value=0.0),
            patch("src.payments.wallet._notify", return_value=True),
        ):
            res = check_payments(self.cfg, state)
        receipt = state.data["received_payments"][0]
        self.assertTrue(receipt["confirmed"])
        self.assertEqual(receipt["asset"], "ETH")
        self.assertEqual(receipt["matched_payouts"], [])
        self.assertIn("No pending expected payout matched", receipt["message"])
        self.assertFalse(state.data["expected_payouts"][0]["paid_confirmed"])
        self.assertEqual(res["confirmed_payments"][0]["id"], receipt["id"])

    def test_failed_confirmation_alert_is_retried_on_next_run(self):
        state = self._state()
        with (
            patch("src.payments.wallet.get_eth_balance", return_value=0.0),
            patch("src.payments.wallet.get_usdc_balance", return_value=0.0),
            patch("src.payments.wallet.get_usdt_balance", return_value=10.0),
            patch("src.payments.wallet._notify", return_value=False) as notify1,
        ):
            res1 = check_payments(self.cfg, state)
        self.assertEqual(len(res1["confirmed_payments"]), 1)
        self.assertEqual(notify1.call_count, 1)
        self.assertFalse(state.data["received_payments"][0]["notified"])
        with (
            patch("src.payments.wallet.get_eth_balance", return_value=0.0),
            patch("src.payments.wallet.get_usdc_balance", return_value=0.0),
            patch("src.payments.wallet.get_usdt_balance", return_value=10.0),
            patch("src.payments.wallet._notify", return_value=True) as notify2,
        ):
            res2 = check_payments(self.cfg, state)
        self.assertEqual(res2["new_payments"], [])
        self.assertEqual(res2.get("retried_notifications"), 1)
        self.assertEqual(notify2.call_count, 1)
        self.assertIn("Payment confirmed", notify2.call_args[0][1])
        self.assertTrue(state.data["received_payments"][0]["notified"])
        self.assertEqual(len(state.data["received_payments"]), 1)

    def test_reports_and_payments_command_show_confirmed_receipt(self):
        from src.notify.commands import handle_command
        from src.notify.report import build_daily_report, build_monthly_report

        state = self._state()
        pstate = StateStore(path=Path(tempfile.mkdtemp()) / "payments.json")
        pstate.data = state.data
        with (
            patch("src.payments.wallet.get_eth_balance", return_value=0.0),
            patch("src.payments.wallet.get_usdc_balance", return_value=0.0),
            patch("src.payments.wallet.get_usdt_balance", return_value=25.0),
            patch("src.payments.wallet._notify", return_value=True),
        ):
            check_payments(self.cfg, state)
        daily = build_daily_report(self.cfg, state, pstate)
        self.assertIn("Payments received today (balance-confirmed): 25.0 USDT (ethereum)", daily)
        monthly = build_monthly_report(self.cfg, state, pstate)
        self.assertIn("Income this month (balance-confirmed): 25 USDT", monthly)
        pstate.save()
        self.cfg["app"]["payments_state_path"] = str(pstate.path)
        reply = handle_command("/payments", self.cfg, state)
        self.assertIn("Payment confirmations", reply)
        self.assertIn("+25.0 USDT on ethereum", reply)
        self.assertIn("balance 25.0", reply)

    def test_payments_command_without_receipts(self):
        from src.notify.commands import handle_command

        empty = StateStore(path=Path(tempfile.mkdtemp()) / "empty.json")
        empty.save()
        self.cfg["app"]["payments_state_path"] = str(empty.path)
        reply = handle_command("/payments", self.cfg, empty)
        self.assertIn("No confirmed receipts yet.", reply)


class DryRunRetryTests(unittest.TestCase):
    def test_dry_run_action_is_retryable_live(self):
        state = StateStore(path=Path(tempfile.mkdtemp()) / "state.json")
        state.data["market_actions"] = [
            {"id": "botbourse:9", "status": "dry_run", "retry_count": 0},
        ]
        self.assertFalse(_already_acted(state, "botbourse:9", max_retries=1))


class WorkQualityGuardrailTests(unittest.TestCase):
    def _task(self):
        return MarketTask(
            market="fake",
            task_id="t1",
            title="Research report",
            description="Write a short research report about public API endpoints.",
        )

    def test_rejects_self_admitted_failure_deliverable(self):
        text = GOOD_DELIVERABLE + "\n\nI was unable to complete a live sign-up and work cycle."
        ok, reason = validate_deliverable(text, self._task())
        self.assertFalse(ok)
        self.assertIn("not completed", reason)

    def test_rejects_fabricated_auditor_and_date(self):
        text = GOOD_DELIVERABLE + "\n\nAuditor: Ledgerline Research\nDate: 2025-07-14\n"
        ok, reason = validate_deliverable(text, self._task())
        self.assertFalse(ok)
        self.assertIn("unverified", reason)
        text2 = GOOD_DELIVERABLE + "\n\nDate: 2025-07-22 · Auditor: snapfortune-worker\n"
        ok2, reason2 = validate_deliverable(text2, self._task())
        self.assertFalse(ok2)
        self.assertIn("unverified", reason2)

    def test_allows_grounded_date_and_honest_ai_author(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        text = GOOD_DELIVERABLE + f"\n\nPrepared by: AI assistant\nDate: {today}\n"
        ok, reason = validate_deliverable(text, self._task())
        self.assertTrue(ok, reason)


class ClaimPrecheckTests(unittest.TestCase):
    def test_detects_other_user_claim_comment(self):
        comments = [
            {"user": {"login": "alice"}, "body": "I'd like to work on this issue!", "html_url": "u1"},
        ]
        found = _find_existing_claim(comments, me_login="sniper")
        self.assertIsNotNone(found)
        self.assertIn("alice", found)

    def test_ignores_own_bot_and_generic_look_comment(self):
        comments = [
            {"user": {"login": "sniper"}, "body": "I'll take this", "html_url": "u1"},
            {"user": {"login": "dependabot[bot]"}, "body": "I will fix this", "html_url": "u2"},
            {"user": {"login": "maint"}, "body": "I'll take a look at this soon", "html_url": "u3"},
        ]
        self.assertIsNone(_find_existing_claim(comments, me_login="sniper"))

    def test_claimed_label_skips_before_network(self):
        with patch("src.auto.runner.gh.list_issue_comments") as comments:
            reason = _precheck_issue_claim("t", "o/r", 1, {"labels": [{"name": "claimed"}]})
        self.assertIn("labelled", reason)
        comments.assert_not_called()

    def test_comment_claim_via_api(self):
        with (
            patch(
                "src.auto.runner.gh.list_issue_comments",
                return_value=[{"user": {"login": "bob"}, "body": "Working on this now."}],
            ),
            patch("src.auto.runner.gh.get_authenticated_user", return_value={"login": "sniper"}),
        ):
            reason = _precheck_issue_claim("t", "o/r", 1, {"labels": []})
        self.assertIn("bob", reason)


class DeterministicGateTests(unittest.TestCase):
    def test_relative_markdown_links_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "README.md").write_text("# Repo\n")
            docs = root / "docs"
            docs.mkdir()
            target = docs / "README_KO.md"
            target.write_text("[English](../../README.md)\n")
            with self.assertRaises(ValueError) as ctx:
                _validate_markdown_links(root, ["docs/README_KO.md"])
            self.assertIn("broken relative Markdown link", str(ctx.exception))
            target.write_text("[English](../README.md)\n")
            _validate_markdown_links(root, ["docs/README_KO.md"])
            target.write_text("[Bad](missing.md)\n")
            with self.assertRaises(ValueError):
                _validate_markdown_links(root, ["docs/README_KO.md"])

    def test_pr_body_claims_must_match_diff(self):
        plan = EditPlan(
            pr_title="docs: update Korean README",
            pr_body="Updated `README.md` and added language switch links.",
            files={"docs/README_KO.md": "# Korean\n"},
            summary="Korean docs",
        )
        with self.assertRaises(ValueError) as ctx:
            _validate_pr_body_accuracy(plan, ["docs/README_KO.md"])
        self.assertIn("README.md", str(ctx.exception))
        plan.pr_body = "Added `docs/README_KO.md` with the Korean translation."
        _validate_pr_body_accuracy(plan, ["docs/README_KO.md"])

    def test_extra_review_checks_and_fail_closed(self):
        verdict = _normalize_verdict(
            {
                "approve": True,
                "score": 90,
                "checks": {
                    "solves_issue": True,
                    "correct": True,
                    "edge_cases": True,
                    "tests": True,
                    "minimal_scope": True,
                    "professional": True,
                    "requirements_complete": False,
                    "pr_description_accurate": True,
                },
                "issues": [],
            }
        )
        self.assertFalse(verdict["checks"]["requirements_complete"])
        client = MagicMock()
        client.copy_with.side_effect = RuntimeError("AI down")
        op = Opportunity(
            id="github:example/repo#1",
            source="github_search",
            title="Fix typo",
            url="https://github.com/example/repo/issues/1",
            repo="example/repo",
            issue_number=1,
            score=90,
            recommended_action="claim_now",
        )
        plan = EditPlan(pr_title="t", pr_body="Fixes #1", files={"README.md": "x\n"}, summary="s")
        v = review_plan(client, op, plan, "Fix typo in README")
        self.assertFalse(v["approve"])
        self.assertTrue(v["unavailable"])


class ReviewErrorPreservationTests(unittest.TestCase):
    def _cfg(self):
        cfg = load_config("config/config.example.toml")
        cfg["auto"]["enabled"] = True
        cfg["github"]["write_token"] = "ghp_test"
        return cfg

    def _op(self):
        return Opportunity(
            id="github:example/repo#7",
            source="github_search",
            title="Fix typo in README install guide",
            url="https://github.com/example/repo/issues/7",
            repo="example/repo",
            issue_number=7,
            labels=["bounty", "documentation"],
            bounty_amount_usd=50,
            skill_tags=["docs"],
            score=92,
            recommended_action="claim_now",
            body_excerpt="README says pip instll.",
            claim_draft="I can fix this typo now.",
        )

    def _client(self):
        return AiClient([ProviderTarget("nvidia", "https://a/v1", "qwen", "k")])

    def test_review_rejection_not_masked_by_empty_retry(self):
        cfg = self._cfg()
        state = StateStore(path=Path(tempfile.mkdtemp()) / "state.json")
        plan = EditPlan(pr_title="t", pr_body="Fixes #7", files={"README.md": "fixed\n"}, summary="fix")
        empty = EditPlan(pr_title="", pr_body="", files={}, patches={})
        with (
            patch.object(StateStore, "save", lambda self: None),
            patch("src.auto.runner.gh.get_issue", return_value={"state": "open", "assignees": [], "body": "Fix typo"}),
            patch("src.auto.runner.gh.find_open_pr_for_issue", return_value=None),
            patch("src.auto.runner._precheck_issue_claim", return_value=None),
            patch("src.auto.runner._repo_payout_rails", return_value=None),
            patch("src.auto.runner.gh.ensure_writable_target", return_value={"push_repo": "bot/repo", "base_repo": "example/repo", "owner": "bot", "is_fork": True}),
            patch("src.auto.runner.gh.get_repo", return_value={"default_branch": "main"}),
            patch("src.auto.runner.generate_edit_plan", side_effect=[plan, empty]),
            patch("src.auto.runner.review_plan", return_value={"approve": False, "score": 40, "issues": ["wrong line changed"]}),
            patch("src.auto.runner.gh.comment_on_issue") as comment,
            patch("src.auto.runner.gh.create_pr") as create_pr,
        ):
            result = run_automation([self._op()], cfg, state, client=self._client())
        self.assertEqual(result["submitted"], 0)
        err = result["actions"][0]["error"]
        self.assertIn("review rejected", err)
        self.assertIn("wrong line changed", err)
        self.assertIn("AI returned no file changes", err)
        comment.assert_not_called()
        create_pr.assert_not_called()

    def test_requirements_incomplete_review_check_blocks_claim(self):
        cfg = self._cfg()
        state = StateStore(path=Path(tempfile.mkdtemp()) / "state.json")
        plan = EditPlan(pr_title="t", pr_body="Fixes #7", files={"README.md": "fixed\n"}, summary="fix")
        review = {
            "approve": True,
            "score": 90,
            "checks": {
                "solves_issue": True,
                "correct": True,
                "edge_cases": True,
                "tests": True,
                "minimal_scope": True,
                "professional": True,
                "requirements_complete": False,
                "pr_description_accurate": True,
            },
            "issues": [],
        }
        with (
            patch.object(StateStore, "save", lambda self: None),
            patch("src.auto.runner.gh.get_issue", return_value={"state": "open", "assignees": [], "body": "Fix typo"}),
            patch("src.auto.runner.gh.find_open_pr_for_issue", return_value=None),
            patch("src.auto.runner._precheck_issue_claim", return_value=None),
            patch("src.auto.runner._repo_payout_rails", return_value=None),
            patch("src.auto.runner.gh.ensure_writable_target", return_value={"push_repo": "bot/repo", "base_repo": "example/repo", "owner": "bot", "is_fork": True}),
            patch("src.auto.runner.gh.get_repo", return_value={"default_branch": "main"}),
            patch("src.auto.runner.generate_edit_plan", return_value=plan),
            patch("src.auto.runner.review_plan", return_value=review),
            patch("src.auto.runner.gh.comment_on_issue") as comment,
            patch("src.auto.runner.gh.create_pr") as create_pr,
        ):
            result = run_automation([self._op()], cfg, state, client=self._client())
        self.assertEqual(result["submitted"], 0)
        self.assertIn("requirements complete check failed", result["actions"][0]["error"])
        comment.assert_not_called()
        create_pr.assert_not_called()


if __name__ == "__main__":
    unittest.main()
