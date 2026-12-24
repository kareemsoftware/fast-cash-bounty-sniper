import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from src.ai.client import AiClient, ProviderTarget
from src.auto.runner import _op_declared_rail, _payout_is_collectable, monitor_pending_prs, run_automation
from src.collectors.issuehunt import collect_issuehunt_bounties
from src.collectors.opire import _price_to_usd, collect_opire_bounties
from src.collectors.superteam import collect_superteam_listings
from src.core.config import load_config
from src.core.http import HttpResponse
from src.core.link_enrich import enrich_linked_prs
from src.core.models import Opportunity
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
    return HttpResponse(status=200, data=data, headers={}, url="https://example.test")


OPIRE_PAYLOAD = [
    {
        "id": "r1",
        "title": "Fix login bug",
        "url": "https://github.com/acme/app/issues/42",
        "project": {"url": "https://github.com/acme/app", "name": "app"},
        "pendingPrice": {"value": 10000, "unit": "USD_CENT"},
        "claimerUsers": [],
        "tryingUsers": [],
        "createdAt": "2026-12-01T00:00:00Z",
        "programmingLanguages": ["Python"],
    },
    {
        "id": "r2",
        "title": "Already claimed",
        "url": "https://github.com/acme/app/issues/43",
        "project": {"url": "https://github.com/acme/app"},
        "pendingPrice": {"value": 5000, "unit": "USD_CENT"},
        "claimerUsers": [{"username": "someone"}],
        "tryingUsers": [],
    },
    {
        "id": "r3",
        "title": "Bad unit",
        "url": "https://github.com/acme/app/issues/44",
        "project": {"url": "https://github.com/acme/app"},
        "pendingPrice": {"value": 5, "unit": "BTC"},
        "claimerUsers": [],
        "tryingUsers": [],
    },
]

ISSUEHUNT_PAYLOAD = {
    "issues": [
        {
            "number": 1,
            "title": "Funded open issue",
            "githubState": "open",
            "isPullRequest": False,
            "depositAmount": 2000,
            "body": "Please fix this thing",
            "userName": "reporter",
            "updatedAt": "2026-12-01T00:00:00Z",
        },
        {"number": 2, "title": "Unfunded", "githubState": "open", "isPullRequest": False, "depositAmount": 0},
        {"number": 3, "title": "Closed", "githubState": "closed", "isPullRequest": False, "depositAmount": 500},
        {"number": 4, "title": "A PR", "githubState": "open", "isPullRequest": True, "depositAmount": 500},
    ]
}


def _listing(slug, **overrides):
    base = {
        "id": slug,
        "slug": slug,
        "title": f"Listing {slug}",
        "status": "OPEN",
        "token": "USDC",
        "rewardAmount": 125,
        "deadline": None,
        "type": "bounty",
        "agentAccess": "HUMAN_ONLY",
        "sponsor": {"name": "Acme Sponsor"},
    }
    base.update(overrides)
    return base


class OpireCollectorTests(unittest.TestCase):
    def test_parses_rewards(self):
        cfg = {"opire": {"enabled": True}}
        with patch("src.collectors.opire.http_get_json", return_value=_resp(OPIRE_PAYLOAD)):
            items = collect_opire_bounties(cfg)
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0].id, "github:acme/app#42")  # merges with GitHub search
        self.assertEqual(items[0].bounty_amount_usd, 100.0)  # 10000 USD_CENT -> $100
        self.assertEqual(items[0].source, "opire")
        self.assertFalse(items[0].has_assignee)
        self.assertTrue(items[1].has_assignee)  # claimerUsers present
        self.assertIsNone(items[2].bounty_amount_usd)  # unknown unit -> no guess

    def test_skips_rewards_whose_issue_is_closed(self):
        # The Opire feed lags: issue #42 is closed on GitHub, #43/#44 stay open.
        def fake_get(url, **kwargs):
            if "/repos/" in url:
                if url.endswith("/issues/42"):
                    return _resp({"state": "closed"})
                return _resp({"state": "open"})
            return _resp(OPIRE_PAYLOAD)

        cfg = {"opire": {"enabled": True}}
        with patch("src.collectors.opire.http_get_json", side_effect=fake_get):
            items = collect_opire_bounties(cfg)
        self.assertEqual([i.id for i in items], ["github:acme/app#43", "github:acme/app#44"])

    def test_state_check_fails_open_on_error(self):
        # A broken state check must never drop valid rewards.
        def fake_get(url, **kwargs):
            if "/repos/" in url:
                raise RuntimeError("github down")
            return _resp(OPIRE_PAYLOAD)

        cfg = {"opire": {"enabled": True}}
        with patch("src.collectors.opire.http_get_json", side_effect=fake_get):
            items = collect_opire_bounties(cfg)
        self.assertEqual(len(items), 3)

    def test_disabled_returns_empty(self):
        self.assertEqual(collect_opire_bounties({"opire": {"enabled": False}}), [])

    def test_http_error_is_swallowed(self):
        from src.core.http import HttpError

        with patch("src.collectors.opire.http_get_json", side_effect=HttpError(500, "u", "boom")):
            self.assertEqual(collect_opire_bounties({"opire": {"enabled": True}}), [])

    def test_price_conversion(self):
        self.assertEqual(_price_to_usd({"value": 250, "unit": "USD_CENT"}), 2.5)
        self.assertEqual(_price_to_usd({"value": 10, "unit": "USD"}), 10.0)
        self.assertIsNone(_price_to_usd({"value": 5, "unit": "BTC"}))
        self.assertIsNone(_price_to_usd(None))


class IssueHuntCollectorTests(unittest.TestCase):
    def test_filters_and_amounts(self):
        cfg = {"issuehunt": {"enabled": True, "repos": ["acme/app"]}}
        with patch("src.collectors.issuehunt.http_get_json", return_value=_resp(ISSUEHUNT_PAYLOAD)) as m:
            items = collect_issuehunt_bounties(cfg)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].id, "github:acme/app#1")
        self.assertEqual(items[0].bounty_amount_usd, 20.0)  # 2000 cents -> $20
        self.assertEqual(items[0].source, "issuehunt")
        m.assert_called_once()

    def test_no_repos_configured(self):
        self.assertEqual(collect_issuehunt_bounties({"issuehunt": {"enabled": True, "repos": []}}), [])

    def test_disabled(self):
        cfg = {"issuehunt": {"enabled": False, "repos": ["acme/app"]}}
        self.assertEqual(collect_issuehunt_bounties(cfg), [])


class SuperteamCollectorTests(unittest.TestCase):
    def test_parses_flags_and_filters(self):
        future = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
        past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        payload = [
            _listing("a", deadline=future),
            _listing("b", deadline=past),  # expired -> dropped
            _listing("c", status="CLOSED"),  # not open -> dropped
            _listing("d", token="ETH", rewardAmount=1, agentAccess="AGENT_ALLOWED"),  # non-stable -> no USD
        ]
        cfg = {"superteam": {"enabled": True}}
        with patch("src.collectors.superteam.http_get_json", return_value=_resp(payload)):
            items = collect_superteam_listings(cfg)
        by_id = {i.id: i for i in items}
        self.assertEqual(set(by_id), {"superteam:a", "superteam:d"})
        self.assertEqual(by_id["superteam:a"].bounty_amount_usd, 125.0)
        self.assertEqual(by_id["superteam:a"].currency, "USD")
        self.assertTrue(by_id["superteam:a"].human_required)  # HUMAN_ONLY
        self.assertEqual(by_id["superteam:a"].url, "https://earn.superteam.fun/listing/a")
        self.assertIsNone(by_id["superteam:d"].bounty_amount_usd)
        self.assertEqual(by_id["superteam:d"].currency, "ETH")
        self.assertFalse(by_id["superteam:d"].human_required)  # default agentAccess missing

    def test_disabled(self):
        self.assertEqual(collect_superteam_listings({"superteam": {"enabled": False}}), [])


class MergeTests(unittest.TestCase):
    def test_opire_merges_with_github_search(self):
        gh_op = Opportunity(
            id="github:acme/app#42",
            source="github_search",
            title="Fix login bug",
            url="https://github.com/acme/app/issues/42",
            repo="acme/app",
            issue_number=42,
        )
        opire_op = Opportunity(
            id="github:acme/app#42",
            source="opire",
            title="Fix login bug",
            url="https://github.com/acme/app/issues/42",
            repo="acme/app",
            issue_number=42,
            bounty_amount_usd=100.0,
        )
        merged = merge_opportunities([gh_op, opire_op])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].source, "github_search+opire")
        self.assertEqual(merged[0].bounty_amount_usd, 100.0)


class LinkEnrichTests(unittest.TestCase):
    def _op(self):
        return Opportunity(
            id="github:acme/app#1",
            source="github_search",
            title="t",
            url="https://github.com/acme/app/issues/1",
            repo="acme/app",
            issue_number=1,
        )

    def test_updates_linked_pr_count(self):
        op = self._op()
        cfg = load_config("config/config.example.toml")
        cfg["github"]["token"] = "ghp_test"
        resp = _resp({"data": {"repository": {"issue": {"closedByPullRequestsReferences": {"totalCount": 2}}}}})
        with patch("src.core.link_enrich.http_post_json", return_value=resp):
            n = enrich_linked_prs([op], cfg)
        self.assertEqual(n, 1)
        self.assertEqual(op.linked_pr_count, 2)

    def test_no_token_skips(self):
        cfg = load_config("config/config.example.toml")
        cfg["github"]["token"] = ""
        self.assertEqual(enrich_linked_prs([self._op()], cfg), 0)

    def test_stops_on_rate_limit(self):
        from src.core.http import HttpError

        ops = [self._op() for _ in range(3)]
        cfg = load_config("config/config.example.toml")
        cfg["github"]["token"] = "ghp_test"
        calls = []

        def _boom(*args, **kwargs):
            calls.append(1)
            raise HttpError(403, "u", "rate limited")

        with patch("src.core.link_enrich.http_post_json", side_effect=_boom):
            n = enrich_linked_prs(ops, cfg)
        self.assertEqual(n, 0)
        self.assertEqual(len(calls), 1)  # stopped after first 403


class HumanOnlyGuardTests(unittest.TestCase):
    def _op(self):
        return Opportunity(
            id="superteam:x",
            source="superteam",
            title="Human only listing",
            url="https://earn.superteam.fun/listing/x",
            repo="Acme Sponsor",
            issue_number=1,
            score=90,
            recommended_action="claim_now",
            human_required=True,
        )

    def _cfg(self):
        cfg = load_config("config/config.example.toml")
        cfg["auto"]["enabled"] = True
        cfg["app"]["dry_run"] = True
        cfg["github"]["write_token"] = "ghp_test"
        return cfg

    def _client(self):
        return AiClient([ProviderTarget("nvidia", "https://a/v1", "qwen", "k")])

    def test_default_skips_human_only(self):
        # compete_human_only defaults to False (Dec 2026 operator decision):
        # human-only listings stay notify-only to respect platform rules.
        state = StateStore(path=Path("/tmp/unused-state.json"))
        result = run_automation([self._op()], self._cfg(), state, client=self._client())
        self.assertEqual(result["attempted"], 0)

    def test_competes_when_enabled(self):
        cfg = self._cfg()
        cfg["auto"]["compete_human_only"] = True
        state = StateStore(path=Path("/tmp/unused-state.json"))
        result = run_automation([self._op()], cfg, state, client=self._client())
        self.assertEqual(result["attempted"], 1)


class CryptoOnlyRailGateTests(unittest.TestCase):
    """The crypto_only gate skips payout rails the bot's wallets can never collect."""

    def _op(self, rail=None):
        labels = ["bounty"]
        if rail:
            labels.append(f"rail:{rail}")
        return Opportunity(
            id="superteam:crypto-gate",
            source="superteam",  # funded source -> passes the funding gate
            title="Fix the parser crash",
            url="https://earn.superteam.fun/listing/crypto-gate",
            repo="acme/tool",
            issue_number=1,
            score=90,
            recommended_action="claim_now",
            labels=labels,
        )

    def _cfg(self):
        cfg = load_config("config/config.example.toml")
        cfg["auto"]["enabled"] = True
        cfg["app"]["dry_run"] = True
        cfg["github"]["write_token"] = "ghp_test"
        return cfg

    def _client(self):
        return AiClient([ProviderTarget("nvidia", "https://a/v1", "qwen", "k")])

    def _attempted(self, op, cfg=None):
        state = StateStore(path=Path("/tmp/unused-state.json"))
        result = run_automation([op], cfg or self._cfg(), state, client=self._client())
        return result["attempted"]

    def test_fiat_rail_gated_by_default(self):
        # Stripe/PayPal/Bank rails can never be collected into crypto wallets.
        self.assertEqual(self._attempted(self._op(rail="stripe")), 0)

    def test_credits_rail_gated_by_default(self):
        self.assertEqual(self._attempted(self._op(rail="credits")), 0)

    def test_crypto_rail_passes(self):
        self.assertEqual(self._attempted(self._op(rail="usdc")), 1)

    def test_x402_rail_passes(self):
        # x402 settles in USDC on Base — a rail the bot CAN collect.
        self.assertEqual(self._attempted(self._op(rail="x402")), 1)

    def test_unlabeled_rail_fails_open(self):
        # No rail label = not blocked here; the funding gate decides.
        self.assertEqual(self._attempted(self._op()), 1)

    def test_crypto_only_disabled_allows_fiat(self):
        cfg = self._cfg()
        cfg["auto"]["crypto_only"] = False
        self.assertEqual(self._attempted(self._op(rail="stripe"), cfg), 1)

    def test_helper_semantics(self):
        self.assertFalse(_payout_is_collectable(self._op(rail="stripe")))
        self.assertFalse(_payout_is_collectable(self._op(rail="paypal")))
        self.assertFalse(_payout_is_collectable(self._op(rail="credits")))
        self.assertTrue(_payout_is_collectable(self._op(rail="usdc")))
        self.assertTrue(_payout_is_collectable(self._op(rail="x402")))
        self.assertTrue(_payout_is_collectable(self._op(rail="solana")))
        self.assertTrue(_payout_is_collectable(self._op()))  # unlabeled fails open
        self.assertEqual(_op_declared_rail(self._op(rail="usdc")), "usdc")
        self.assertIsNone(_op_declared_rail(self._op()))


class MonthlyPayoutReportTests(unittest.TestCase):
    def test_monthly_report_includes_payout_line(self):
        from src.notify.report import build_monthly_report

        state = StateStore(path=Path("/tmp/unused-state.json"))
        now_iso = datetime.now(timezone.utc).isoformat()
        state.data["expected_payouts"] = [
            {"id": "github:acme/app#5", "amount_usd": 100.0, "paid_confirmed": False, "merged_at": now_iso},
            {"id": "github:acme/app#6", "amount_usd": 50.0, "paid_confirmed": True, "merged_at": now_iso},
        ]
        cfg = load_config("config/config.example.toml")
        text = build_monthly_report(cfg, state)
        self.assertIn("$100 pending payment", text)
        self.assertIn("$50 confirmed", text)
        self.assertIn("(2 PRs this month)", text)


class ExpectedPayoutTests(unittest.TestCase):
    def test_merge_records_expected_payout(self):
        cfg = load_config("config/config.example.toml")
        cfg["github"]["write_token"] = "ghp_test"
        state = StateStore(path=Path("/tmp/unused-state.json"))
        state.data["auto_actions"] = [
            {
                "id": "github:acme/app#5",
                "repo": "acme/app",
                "number": 5,
                "title": "Fix bug",
                "status": "submitted",
                "pr_url": "https://github.com/acme/app/pull/9",
                "bounty_amount_usd": 100.0,
                "currency": "USD",
                "source": "github_search",
            }
        ]
        with (
            patch(
                "src.auto.runner.gh.get_pull",
                return_value={"merged": True, "merged_at": "2026-12-20T00:00:00Z", "state": "closed"},
            ),
            patch("src.auto.runner.send_telegram_text"),
            patch("src.auto.runner.format_payout_line", return_value=""),
            patch("src.auto.runner.record_outcome"),
        ):
            result = monitor_pending_prs(cfg, state)
        self.assertEqual(result["merged"], 1)
        payouts = state.data["expected_payouts"]
        self.assertEqual(len(payouts), 1)
        self.assertEqual(payouts[0]["id"], "github:acme/app#5")
        self.assertEqual(payouts[0]["amount_usd"], 100.0)
        self.assertFalse(payouts[0]["paid_confirmed"])


if __name__ == "__main__":
    unittest.main()