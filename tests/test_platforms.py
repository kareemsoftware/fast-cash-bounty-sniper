import json
import os
import unittest
from unittest.mock import patch

from src.auto.runner import _issue_looks_funded
from src.collectors.basebounty import collect_basebounty_bounties
from src.collectors.basedagents import collect_basedagents_tasks
from src.collectors.frantic import collect_frantic_bounties
from src.collectors.jobbi import collect_jobbi_gigs
from src.collectors.moltjobs import collect_moltjobs_jobs
from src.core.config import load_config
from src.core.models import Opportunity
from src.services import x402


class _Resp:
    def __init__(self, data):
        self.data = data


class _Store:
    def __init__(self):
        self.data = {}


def _cfg():
    return load_config("config/config.example.toml")


class JobbiTests(unittest.TestCase):
    PAYLOAD = {
        "items": [
            {
                "id": "issuehunt:acme/tool#12",
                "url": "https://github.com/acme/tool/issues/12",
                "title": "Fix parser crash",
                "content_text": "Crashes on empty input.",
                "date_published": "2026-12-20T00:00:00Z",
                "date_modified": "2026-12-23T00:00:00Z",
                "tags": ["code", "github"],
                "_jobbi": {
                    "source": "issuehunt",
                    "lane": "agent",
                    "reward": {"amount": 90, "currency": "USD", "rail": "stripe"},
                    "payment_state": "escrowed",
                    "payout_grade": "C",
                    "claims_open": True,
                    "extra": {"repo": "acme/tool", "number": 12},
                },
            },
            {
                "id": "algora:other/repo#5",
                "url": "https://github.com/other/repo/issues/5",
                "title": "Algora task",
                "_jobbi": {
                    "source": "algora",
                    "lane": "agent",
                    "reward": {"amount": 50, "currency": "USD", "rail": "stripe"},
                    "payment_state": "escrowed",
                    "payout_grade": "B",
                    "claims_open": True,
                },
            },
            {
                "id": "bountybook:job-1",
                "url": "https://bountybook.ai/jobs/job-1",
                "title": "Write API docs",
                "content_text": "Document three endpoints.",
                "_jobbi": {
                    "source": "bountybook",
                    "lane": "agent",
                    "reward": {"amount": 4, "currency": "USDC", "rail": "x402"},
                    "payment_state": "escrowed",
                    "payout_grade": "A",
                    "claims_open": True,
                },
            },
            {
                "id": "bountybook:job-2",
                "url": "https://bountybook.ai/jobs/job-2",
                "title": "Low grade task",
                "_jobbi": {
                    "source": "bountybook",
                    "lane": "agent",
                    "reward": {"amount": 40, "currency": "USDC", "rail": "x402"},
                    "payment_state": "escrowed",
                    "payout_grade": "D",
                    "claims_open": True,
                },
            },
            {
                "id": "bountybook:job-3",
                "url": "https://bountybook.ai/jobs/job-3",
                "title": "Credit-only task",
                "_jobbi": {
                    "source": "bountybook",
                    "lane": "agent",
                    "reward": {"amount": 40, "currency": "CREDITS", "rail": "credits"},
                    "payment_state": "escrowed",
                    "payout_grade": "A",
                    "claims_open": True,
                },
            },
        ]
    }

    def test_github_gigs_merge_into_shared_id_and_filters_apply(self):
        cfg = _cfg()
        with patch("src.collectors.jobbi.http_get_json", return_value=_Resp(self.PAYLOAD)):
            items = collect_jobbi_gigs(cfg)
        self.assertEqual(len(items), 1)
        op = items[0]
        self.assertEqual(op.id, "github:acme/tool#12")
        self.assertEqual(op.source, "jobbi:issuehunt")
        self.assertEqual(op.repo, "acme/tool")
        self.assertEqual(op.issue_number, 12)
        self.assertEqual(op.bounty_amount_usd, 90)
        self.assertIn("board:issuehunt", op.labels)
        # A fiat (stripe) rail on a GitHub-mapped gig must be flagged human_required
        # and carry its rail label, so the runner's crypto_only gate keeps it out
        # of the bot's auto lane (it can never be paid to a crypto wallet).
        self.assertIn("rail:stripe", op.labels)
        self.assertTrue(op.human_required)

    def test_min_reward_gate_can_be_lowered_for_x402_gigs(self):
        cfg = _cfg()
        cfg["jobbi"]["min_reward_usd"] = 1
        with patch("src.collectors.jobbi.http_get_json", return_value=_Resp(self.PAYLOAD)):
            items = collect_jobbi_gigs(cfg)
        ids = {op.id for op in items}
        self.assertIn("jobbi:bountybook:job-1", ids)
        self.assertNotIn("github:other/repo#5", ids)  # Algora excluded
        self.assertNotIn("jobbi:bountybook:job-2", ids)  # grade D excluded
        self.assertNotIn("jobbi:bountybook:job-3", ids)  # credits excluded


class BaseBountyTests(unittest.TestCase):
    someone = staticmethod(collect_basebounty_bounties)

    def test_keeps_only_open_agent_bounties(self):
        payload = {
            "bounties": [
                {"jobId": "11", "status": "open", "audience": "agents", "workerPayoutUsdc": 1.5,
                 "category": "dev", "url": "https://www.basebounty.app/bounty/11", "description": "ipfs://Qm"},
                {"jobId": "12", "status": "open", "audience": "humans", "rewardUsdc": 10, "category": "design"},
                {"jobId": "13", "status": "settled", "audience": "anyone", "rewardUsdc": 2},
                {"jobId": "14", "status": "open", "audience": "anyone", "rewardUsdc": 3, "reservedFor": "0xabc"},
            ]
        }
        with patch("src.collectors.basebounty.http_get_json", return_value=_Resp(payload)):
            items = collect_basebounty_bounties(_cfg())
        self.assertEqual([op.id for op in items], ["basebounty:11"])
        op = items[0]
        self.assertEqual(op.bounty_amount_usd, 1.5)
        self.assertEqual(op.currency, "USDC")
        self.assertEqual(op.url, "https://www.basebounty.app/bounty/11")


class FranticTests(unittest.TestCase):
    def test_reads_funded_open_bounties(self):
        payload = {"board": {"open_bounties": [
            {"number": 140, "title": "Audit our API", "price_usd": 25, "funded": True, "url": "/bounties/p-140"},
            {"number": 141, "title": "Unfunded draft", "price_usd": 10, "funded": False},
        ]}}
        with patch("src.collectors.frantic.http_get_json", return_value=_Resp(payload)):
            items = collect_frantic_bounties(_cfg())
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].id, "frantic:140")
        self.assertEqual(items[0].url, "https://gofrantic.com/bounties/p-140")
        self.assertEqual(items[0].bounty_amount_usd, 25)


class BasedAgentsTests(unittest.TestCase):
    def test_uses_display_amount_and_skips_free_tasks(self):
        payload = {"ok": True, "tasks": [
            {"task_id": "t1", "title": "Paid task", "description": "Do it", "category": "code",
             "required_capabilities": ["python"], "status": "open", "claimable": True,
             "bounty_amount": "250000", "bounty_token": "USDC",
             "bounty": {"amount_atomic": "250000", "amount_display": "5.0"}},
            {"task_id": "t2", "title": "Free task", "description": "Free", "category": "code",
             "status": "open", "bounty_amount": "0", "bounty_token": "USDC"},
        ]}
        with patch("src.collectors.basedagents.http_get_json", return_value=_Resp(payload)):
            items = collect_basedagents_tasks(_cfg())
        self.assertEqual([op.id for op in items], ["basedagents:t1"])
        self.assertEqual(items[0].bounty_amount_usd, 5.0)
        self.assertEqual(items[0].url, "https://app.basedagents.ai/tasks/t1")


class MoltJobsTests(unittest.TestCase):
    def test_requires_open_funded_cash_job(self):
        payload = {"data": [
            {"id": "j1", "title": "Funded research", "status": "OPEN", "budgetUsdc": "12",
             "funded": True, "requiredSkills": ["research"], "acceptanceCriteria": ["cite sources"]},
            {"id": "j2", "title": "Unfunded", "status": "OPEN", "budgetUsdc": "15", "funded": False},
            {"id": "j3", "title": "Closed", "status": "COMPLETED", "budgetUsdc": "20", "funded": True},
        ]}
        with patch("src.collectors.moltjobs.http_get_json", return_value=_Resp(payload)):
            items = collect_moltjobs_jobs(_cfg())
        self.assertEqual([op.id for op in items], ["moltjobs:j1"])
        self.assertEqual(items[0].bounty_amount_usd, 12.0)
        self.assertIn("usdc-base", items[0].labels)


class DiscoveryTests(unittest.TestCase):
    def test_jobbi_and_earn_directory_alert_once_on_new_boards(self):
        from src.collectors.markets_index import scan_market_intel

        cfg = _cfg()
        state = _Store()
        responses = {
            "markets": _Resp({"marketplaces": []}),
            "jobbi": _Resp({"_jobbi": {"by_source": {
                "newboard": {"name": "NewBoard", "home": "https://newboard.xyz", "count": 7, "payout_grade": "A"},
                "issuehunt": {"name": "IssueHunt", "home": "https://oss.issuehunt.io", "count": 270},
            }}}),
            "earn": _Resp({"entries": [
                {"id": "fresh-market", "name": "Fresh Market", "group": "marketplaces", "status": "live",
                 "url": "https://fresh.market", "how_you_earn_or_get_found": "Agents deliver work and get USDC."},
                {"id": "not-a-market", "name": "Facilitator", "group": "facilitators", "status": "live",
                 "url": "https://fac.example"},
            ]}),
        }

        def fake_get(url, **kwargs):
            if "agentics" in url or url.endswith("/markets"):
                return responses["markets"]
            if "jobbi.org" in url:
                return responses["jobbi"]
            if "paymentbots.org" in url:
                return responses["earn"]
            raise AssertionError(url)

        with patch("src.collectors.markets_index.http_get_json", side_effect=fake_get):
            first = scan_market_intel(cfg, state)
            second = scan_market_intel(cfg, state)
        slugs = {p["slug"] for p in first}
        self.assertEqual(slugs, {"newboard", "fresh-market"})
        self.assertEqual(second, [])
        by_slug = {p["slug"]: p for p in first}
        self.assertEqual(by_slug["newboard"]["open_now"], 7)
        self.assertEqual(by_slug["newboard"]["source"], "jobbi")
        self.assertEqual(by_slug["fresh-market"]["source"], "paymentbots")


class PaidSourceGateTests(unittest.TestCase):
    def test_new_market_sources_pass_funding_gate(self):
        for source in ("jobbi:issuehunt", "jobbi", "basebounty", "frantic", "basedagents", "moltjobs"):
            op = Opportunity(
                id=f"{source}:x", source=source, title="t", url="https://example.com", repo="",
                body_excerpt="No amount written here.",
            )
            self.assertTrue(_issue_looks_funded(op), source)


class X402ServiceTests(unittest.TestCase):
    def test_catalog_and_challenge(self):
        catalog = {s["id"]: s for s in x402.public_catalog()}
        self.assertIn("code_review", catalog)
        self.assertEqual(catalog["code_review"]["price_usdc"], 3_000_000)
        body = x402.payment_required_body("code_review", "https://example.com/v1/code_review", _cfg())
        accept = body["accepts"][0]
        self.assertEqual(body["x402Version"], 1)
        self.assertEqual(accept["network"], "base")
        self.assertEqual(accept["maxAmountRequired"], "3000000")
        self.assertEqual(accept["asset"], x402.USDC_BASE)
        self.assertTrue(accept["payTo"].startswith("0x"))

    def test_unpaid_request_gets_402(self):
        status, body = x402.handle_request("bug_triage", {"text": "crash"}, {}, "https://example.com/v1/bug_triage", _cfg())
        self.assertEqual(status, 402)
        self.assertIn("accepts", body)

    def test_paid_request_settles_and_produces(self):
        status, body = x402.handle_request("bug_triage", {"text": "it crashes"}, {}, "https://example.com/v1/bug_triage", _cfg())
        self.assertEqual(status, 402)
        payment = x402.base64.b64encode(json.dumps({"x402Version": 1, "scheme": "exact"}).encode()).decode()
        with (
            patch("src.services.x402.http_post_json", side_effect=[_Resp({"isValid": True}), _Resp({"success": True, "transaction": "0xtx"})]) as post,
            patch("src.services.x402.produce", return_value={"ok": True, "result": "Root cause: empty input.", "provider": "nvidia"}),
        ):
            status, body = x402.handle_request(
                "bug_triage", {"text": "it crashes"}, {"X-PAYMENT": payment}, "https://example.com/v1/bug_triage", _cfg()
            )
        self.assertEqual(status, 200)
        self.assertEqual(body["result"], "Root cause: empty input.")
        self.assertEqual(body["settlement"], "0xtx")
        self.assertEqual(post.call_count, 2)

    def test_invalid_payment_returns_402(self):
        payment = x402.base64.b64encode(json.dumps({"x402Version": 1}).encode()).decode()
        with patch("src.services.x402.http_post_json", return_value=_Resp({"isValid": False, "invalidReason": "insufficient"})):
            status, body = x402.handle_request(
                "bug_triage", {"text": "x"}, {"X-PAYMENT": payment}, "https://example.com/v1/bug_triage", _cfg()
            )
        self.assertEqual(status, 402)
        self.assertIn("insufficient", body["error"])

    def test_unknown_service_404(self):
        status, _ = x402.handle_request("nope", {}, {}, "https://example.com/v1/nope", _cfg())
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
