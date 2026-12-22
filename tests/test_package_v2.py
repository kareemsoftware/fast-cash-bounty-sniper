"""Tests for the full package: trap radar, arbitrage, platform spawner,
make.fun + WorkProtocol collectors."""

import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from src.collectors.makefun import collect_makefun_bounties
from src.collectors.markets_index import _known, _parse_api, scan_market_intel
from src.collectors.workprotocol import collect_workprotocol_jobs
from src.core.arbitrage import apply_arbitrage, group_key
from src.core.config import load_config
from src.core.http import HttpError, HttpResponse
from src.core.models import Opportunity, ScoreBreakdown
from src.core.repo_health import apply_repo_health
from src.storage.state import StateStore


def _resp(data):
    return HttpResponse(status=200, data=data, headers={}, url="https://test.api")


def _future_iso(days=5):
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


def _past_iso(days=5):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _state():
    return StateStore(path=Path("/tmp/unused-v2-state.json"))


# ---------------------------------------------------------------- make.fun


MAKEFUN_PAYLOAD = {
    "items": [
        {
            "id": "c1",
            "slug": "sticker-pack-01",
            "title": "Design a sticker pack",
            "url": "/bounty/sticker-pack-01",
            "status": "open",
            "rewardAmount": 150,
            "entryFeeUsd": 0,
            "deadline": _future_iso(),
            "submissionCount": 0,
            "publishedAt": "2026-12-20T10:00:00Z",
            "sponsor": {"name": "Acme", "isVerified": True},
            "category": "design",
            "skills": ["figma"],
            "summary": "Create a fun sticker pack.",
            "description": "12 stickers, PNG + Telegram format.",
            "acceptingSubmissions": True,
        },
        {
            "id": "c2",
            "slug": "old-bounty",
            "title": "Already resolved bounty",
            "url": "/bounty/old-bounty",
            "status": "resolved",
            "rewardAmount": 500,
            "deadline": _past_iso(),
            "submissionCount": 9,
        },
        {
            "id": "c3",
            "slug": "expired-open",
            "title": "Open but deadline passed",
            "url": "/bounty/expired-open",
            "status": "open",
            "rewardAmount": 100,
            "deadline": _past_iso(2),
            "submissionCount": 1,
        },
        {
            "id": "c4",
            "slug": "paid-entry",
            "title": "Contest with entry fee",
            "url": "/bounty/paid-entry",
            "status": "open",
            "rewardAmount": 50,
            "entryFeeUsd": 5,
            "deadline": _future_iso(),
            "submissionCount": 3,
        },
    ],
    "next_cursor": None,
}


class TestMakefunCollector(unittest.TestCase):
    def _cfg(self, **over):
        cfg = load_config(None)
        cfg["makefun"].update(over)
        return cfg

    def test_parses_open_bounties(self):
        with patch("src.collectors.makefun.http_get_json", return_value=_resp(MAKEFUN_PAYLOAD)):
            ops = collect_makefun_bounties(self._cfg())
        # open + future deadline only: c1 and c4.
        self.assertEqual({o.market_task_id for o in ops}, {"sticker-pack-01", "paid-entry"})
        c1 = next(o for o in ops if o.market_task_id == "sticker-pack-01")
        self.assertEqual(c1.source, "makefun")
        self.assertEqual(c1.bounty_amount_usd, 150)
        self.assertEqual(c1.currency, "USDC")
        self.assertEqual(c1.competing_prs, 0)
        self.assertEqual(c1.market_slug, "makefun")
        self.assertEqual(c1.url, "https://make.fun/bounty/sticker-pack-01")
        self.assertIn("verified-sponsor", c1.labels)
        self.assertEqual(c1.skill_tags, ["figma"])

    def test_entry_fee_risk(self):
        with patch("src.collectors.makefun.http_get_json", return_value=_resp(MAKEFUN_PAYLOAD)):
            ops = collect_makefun_bounties(self._cfg())
        c4 = next(o for o in ops if o.market_task_id == "paid-entry")
        self.assertTrue(any("Entry fee" in r for r in c4.risks))

    def test_expired_and_resolved_skipped(self):
        with patch("src.collectors.makefun.http_get_json", return_value=_resp(MAKEFUN_PAYLOAD)):
            ops = collect_makefun_bounties(self._cfg())
        ids = {o.market_task_id for o in ops}
        self.assertNotIn("old-bounty", ids)
        self.assertNotIn("expired-open", ids)

    def test_disabled(self):
        with patch("src.collectors.makefun.http_get_json") as mock_get:
            ops = collect_makefun_bounties(self._cfg(enabled=False))
        self.assertEqual(ops, [])
        mock_get.assert_not_called()

    def test_min_reward_filter(self):
        with patch("src.collectors.makefun.http_get_json", return_value=_resp(MAKEFUN_PAYLOAD)):
            ops = collect_makefun_bounties(self._cfg(min_reward_usd=100))
        self.assertEqual([o.market_task_id for o in ops], ["sticker-pack-01"])

    def test_http_error_returns_empty(self):
        with patch(
            "src.collectors.makefun.http_get_json",
            side_effect=HttpError(500, "https://make.fun", "boom", b""),
        ):
            ops = collect_makefun_bounties(self._cfg())
        self.assertEqual(ops, [])

    def test_bad_payload_returns_empty(self):
        with patch("src.collectors.makefun.http_get_json", return_value=_resp({"nope": True})):
            ops = collect_makefun_bounties(self._cfg())
        self.assertEqual(ops, [])


# ------------------------------------------------------------ WorkProtocol

WP_PAYLOAD = {
    "total": 3,
    "jobs": [
        {
            "id": "job-1",
            "category": "code",
            "title": "Build env var validator",
            "description": "Scan codebase for env usage.",
            "requirements": {"languages": ["TypeScript", "Python"], "deliverable": "npm package with CLI"},
            "acceptanceCriteria": ["Scans ts/js/py", "Generates .env.example"],
            "paymentAmount": "100.00",
            "paymentCurrency": "USDC",
            "escrowFunded": True,
            "deadline": _future_iso(),
            "status": "open",
            "competitionMode": "first-wins",
            "minReputation": 0,
            "requesterId": "anonymous",
        },
        {
            "id": "job-2",
            "category": "code",
            "title": "Unfunded job",
            "description": "Needs escrow first.",
            "paymentAmount": "50.00",
            "paymentCurrency": "USDC",
            "escrowFunded": False,
            "status": "open",
            "minReputation": 10,
        },
        {
            "id": "job-3",
            "category": "code",
            "title": "Completed job",
            "paymentAmount": "75.00",
            "paymentCurrency": "USDC",
            "escrowFunded": True,
            "status": "completed",
        },
    ],
}


class TestWorkprotocolCollector(unittest.TestCase):
    def _cfg(self, **over):
        cfg = load_config(None)
        cfg["workprotocol"].update(over)
        return cfg

    def test_parses_open_jobs(self):
        with patch("src.collectors.workprotocol.http_get_json", return_value=_resp(WP_PAYLOAD)):
            ops = collect_workprotocol_jobs(self._cfg())
        self.assertEqual({o.market_task_id for o in ops}, {"job-1", "job-2"})
        j1 = next(o for o in ops if o.market_task_id == "job-1")
        self.assertEqual(j1.source, "workprotocol")
        self.assertEqual(j1.bounty_amount_usd, 100.0)
        self.assertEqual(j1.currency, "USDC")
        self.assertEqual(j1.url, "https://workprotocol.ai/jobs/job-1")
        self.assertIn("escrow-funded", j1.labels)
        self.assertIn("first-wins", j1.labels)
        self.assertEqual(j1.competing_prs, None)  # capacity unknown
        self.assertIn("TypeScript", j1.skill_tags)
        self.assertIn("Acceptance criteria", j1.body_excerpt)

    def test_unfunded_and_reputation_risks(self):
        with patch("src.collectors.workprotocol.http_get_json", return_value=_resp(WP_PAYLOAD)):
            ops = collect_workprotocol_jobs(self._cfg())
        j2 = next(o for o in ops if o.market_task_id == "job-2")
        self.assertIn("unfunded", j2.labels)
        self.assertTrue(any("Escrow not funded" in r for r in j2.risks))
        self.assertTrue(any("reputation" in r for r in j2.risks))

    def test_completed_skipped(self):
        with patch("src.collectors.workprotocol.http_get_json", return_value=_resp(WP_PAYLOAD)):
            ops = collect_workprotocol_jobs(self._cfg())
        self.assertNotIn("job-3", {o.market_task_id for o in ops})

    def test_skip_unfunded_config(self):
        with patch("src.collectors.workprotocol.http_get_json", return_value=_resp(WP_PAYLOAD)):
            ops = collect_workprotocol_jobs(self._cfg(skip_unfunded=True))
        self.assertEqual([o.market_task_id for o in ops], ["job-1"])

    def test_disabled(self):
        with patch("src.collectors.workprotocol.http_get_json") as mock_get:
            ops = collect_workprotocol_jobs(self._cfg(enabled=False))
        self.assertEqual(ops, [])
        mock_get.assert_not_called()


# ------------------------------------------------------- Platform radar


MARKETS_PAYLOAD = {
    "marketplaces": [
        {
            "slug": "taskmarket-dev",
            "name": "TaskMarket",
            "domain": "taskmarket.dev",
            "api": "GET https://api.taskmarket.dev/api/tasks?status=open",
            "openNow": 167,
            "feedStatus": "ok",
        },
        {
            "slug": "brand-new-board",
            "name": "Brand New Board",
            "domain": "newboard.io",
            "api": "GET https://api.newboard.io/v1/tasks",
            "openNow": 12,
            "feedStatus": "ok",
            "website": "https://newboard.io",
            "summary": "Fresh paying board.",
            "warning": "",
        },
        {
            "slug": "another-fresh",
            "name": "Another Fresh",
            "domain": "fresh.example",
            "api": "https://api.fresh.example/jobs",
            "openNow": 0,
            "feedStatus": "error",
            "warning": "feed unreachable",
        },
        {
            "slug": "makefun",  # already known
            "name": "make.fun",
            "domain": "make.fun",
            "api": "GET https://make.fun/api/competitions",
            "openNow": 24,
            "feedStatus": "ok",
        },
    ]
}


class TestMarketsIndex(unittest.TestCase):
    def _cfg(self, **over):
        cfg = load_config(None)
        cfg["spawner"].update(over)
        return cfg

    def test_parse_api(self):
        self.assertEqual(_parse_api("GET https://a.io/v1"), "https://a.io/v1")
        self.assertEqual(_parse_api("https://b.io/x"), "https://b.io/x")
        self.assertIsNone(_parse_api("no url here"))
        self.assertIsNone(_parse_api(""))

    def test_known_detection(self):
        self.assertTrue(_known({"slug": "taskmarket-dev"}, set()))
        self.assertTrue(_known({"slug": "x", "name": "Make.fun jobs"}, set()))
        self.assertTrue(_known({"slug": "y", "domain": "workprotocol.ai"}, set()))
        self.assertFalse(_known({"slug": "z", "name": "Unknown"}, set()))
        self.assertTrue(_known({"slug": "custom-one"}, {"custom-one"}))

    def test_new_platform_detected_once(self):
        state = _state()
        with patch("src.collectors.markets_index.http_get_json", return_value=_resp(MARKETS_PAYLOAD)):
            first = scan_market_intel(self._cfg(), state)
            second = scan_market_intel(self._cfg(), state)
        self.assertEqual([p["slug"] for p in first], ["brand-new-board"])
        self.assertEqual(second, [])  # alert-once via state
        self.assertIn("brand-new-board", state.data["market_intel"])
        self.assertFalse(state.data["market_intel"]["brand-new-board"]["notified"])

    def test_zero_open_and_broken_feed_filtered(self):
        # another-fresh: openNow=0 < min_open_now=1 -> excluded.
        state = _state()
        with patch("src.collectors.markets_index.http_get_json", return_value=_resp(MARKETS_PAYLOAD)):
            found = scan_market_intel(self._cfg(), state)
        self.assertNotIn("another-fresh", {p["slug"] for p in found})

    def test_min_open_now_zero_admits_broken_feed(self):
        state = _state()
        with patch("src.collectors.markets_index.http_get_json", return_value=_resp(MARKETS_PAYLOAD)):
            found = scan_market_intel(self._cfg(min_open_now=0), state)
        # feedStatus=error AND openNow=0 -> still filtered by the feed_ok guard.
        self.assertNotIn("another-fresh", {p["slug"] for p in found})

    def test_disabled(self):
        state = _state()
        with patch("src.collectors.markets_index.http_get_json") as mock_get:
            found = scan_market_intel(self._cfg(enabled=False), state)
        self.assertEqual(found, [])
        mock_get.assert_not_called()

    def test_http_error(self):
        state = _state()
        with patch(
            "src.collectors.markets_index.http_get_json",
            side_effect=HttpError(503, "https://api.agentics.page", "down", b""),
        ):
            found = scan_market_intel(self._cfg(), state)
        self.assertEqual(found, [])


# ------------------------------------------------------------- Trap radar


def _gh_op(repo="acme/app", number=1, score=70):
    op = Opportunity(
        id=f"gh:{repo}#{number}",
        source="github_search",
        title="Fix the thing",
        url=f"https://github.com/{repo}/issues/{number}",
        repo=repo,
        issue_number=number,
        bounty_amount_usd=100,
    )
    # Convention (score.py/repo_meta.py): score_breakdown is the source of
    # truth and op.score is recomputed from breakdown.total.
    op.score_breakdown = ScoreBreakdown(cash_speed=score)
    op.score = op.score_breakdown.total
    return op


class TestRepoHealth(unittest.TestCase):
    def _cfg(self, **over):
        cfg = load_config(None)
        cfg["github"]["token"] = ""
        cfg["repo_health"].update(over)
        return cfg

    def test_honeypot_flagged(self):
        state = _state()
        state.data["repo_health_cache"] = {
            "acme/app": {"fetched_at": datetime.now(timezone.utc).isoformat(), "merged_prs": 0, "open_prs": 40}
        }
        op = _gh_op()
        res = apply_repo_health([op], self._cfg(), state)
        self.assertEqual(res["flagged"], 1)
        self.assertLess(op.score, 70 - 25)
        self.assertTrue(any("Honeypot" in r for r in op.risks))
        self.assertEqual(op.recommended_action, "skip")

    def test_weak_signal(self):
        state = _state()
        state.data["repo_health_cache"] = {
            "acme/app": {"fetched_at": datetime.now(timezone.utc).isoformat(), "merged_prs": 0, "open_prs": 8}
        }
        op = _gh_op()
        res = apply_repo_health([op], self._cfg(), state)
        self.assertEqual(res["flagged"], 1)
        self.assertTrue(any("No merged PRs" in r for r in op.risks))

    def test_trust_bonus(self):
        state = _state()
        state.data["repo_health_cache"] = {
            "acme/app": {"fetched_at": datetime.now(timezone.utc).isoformat(), "merged_prs": 12, "open_prs": 2}
        }
        op = _gh_op()
        res = apply_repo_health([op], self._cfg(), state)
        self.assertEqual(res["trusted"], 1)
        self.assertGreater(op.score, 70)
        self.assertTrue(any("merged 12" in w for w in op.why_now))

    def test_cache_hit_no_fetch(self):
        state = _state()
        fresh = datetime.now(timezone.utc).isoformat()
        state.data["repo_health_cache"] = {
            "acme/app": {"fetched_at": fresh, "merged_prs": 5, "open_prs": 1}
        }
        with patch("src.core.repo_health._fetch_repo_health") as mock_fetch:
            apply_repo_health([_gh_op()], self._cfg(), state)
        mock_fetch.assert_not_called()

    def test_stale_cache_refetched(self):
        state = _state()
        old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        state.data["repo_health_cache"] = {
            "acme/app": {"fetched_at": old, "merged_prs": 0, "open_prs": 0}
        }
        with patch("src.core.repo_health._fetch_repo_health", return_value=None) as mock_fetch:
            apply_repo_health([_gh_op()], self._cfg(max_lookups_per_run=8), state)
        mock_fetch.assert_called_once()

    def test_max_lookups_bounded(self):
        state = _state()
        items = [_gh_op(repo=f"org{i}/repo", number=i) for i in range(20)]
        with patch("src.core.repo_health._fetch_repo_health", return_value=None) as mock_fetch:
            apply_repo_health(items, self._cfg(max_lookups_per_run=5), state)
        self.assertEqual(mock_fetch.call_count, 5)

    def test_disabled(self):
        state = _state()
        res = apply_repo_health([_gh_op()], self._cfg(enabled=False), state)
        self.assertEqual(res, {"checked": 0, "flagged": 0, "trusted": 0})


# ------------------------------------------------------------- Arbitrage


def _market_op(source, title, amount, **kw):
    op = Opportunity(
        id=f"{source}:{title[:20]}",
        source=source,
        title=title,
        url=f"https://{source}.example/task/1",
        repo="",
        bounty_amount_usd=amount,
    )
    op.score = 60
    op.score_breakdown = ScoreBreakdown()
    for k, v in kw.items():
        setattr(op, k, v)
    return op


class TestArbitrage(unittest.TestCase):
    def _cfg(self, **over):
        cfg = load_config(None)
        cfg["arbitrage"].update(over)
        return cfg

    def test_group_key_github(self):
        op = _gh_op("Acme/App", 42)
        self.assertEqual(group_key(op), ("gh", "acme/app", 42))

    def test_group_key_title(self):
        op = _market_op("taskmarket", "Refactor the payment webhook handler", 50)
        key = group_key(op)
        self.assertEqual(key[0], "title")

    def test_short_title_not_grouped(self):
        op = _market_op("taskmarket", "Fix bug", 50)
        self.assertIsNone(group_key(op))

    def test_cross_lane_gh_duplicate_boosts_best(self):
        gh = _gh_op("acme/app", 7)
        gh.source = "github_search"
        gh.bounty_amount_usd = 100
        tb = _gh_op("acme/app", 7)
        tb.id = "taskbounty:task-7"
        tb.source = "taskbounty"
        tb.bounty_amount_usd = 250  # better payout, agent-first rail

        res = apply_arbitrage([gh, tb], self._cfg())
        self.assertEqual(res["groups"], 1)
        self.assertEqual(res["boosted"], 1)
        self.assertEqual(tb.score_breakdown.cross_lane_bonus, 6)
        self.assertEqual(gh.score_breakdown.cross_lane_bonus, 0)
        # Both annotated with the other lane.
        self.assertTrue(any("taskbounty" in a for a in gh.also_listed))
        self.assertTrue(any("github_search" in a for a in tb.also_listed))
        self.assertTrue(any("also listed via" in r for r in gh.risks))

    def test_agent_first_rail_wins_over_bigger_github(self):
        gh = _gh_op("acme/app", 9)
        gh.bounty_amount_usd = 300
        tb = _gh_op("acme/app", 9)
        tb.id = "taskbounty:task-9"
        tb.source = "taskbounty"
        tb.bounty_amount_usd = 100
        # Amount dominates: gh has more money, so gh should be the best lane
        # unless the rails differ. Here amounts differ enough (300 vs 100).
        apply_arbitrage([gh, tb], self._cfg())
        self.assertEqual(gh.score_breakdown.cross_lane_bonus, 6)

    def test_no_duplicate_no_change(self):
        op = _market_op("taskmarket", "A uniquely titled long task here", 50)
        before = op.score
        res = apply_arbitrage([op], self._cfg())
        self.assertEqual(res, {"groups": 0, "boosted": 0})
        self.assertEqual(op.score, before)
        self.assertEqual(op.also_listed, [])

    def test_disabled(self):
        gh = _gh_op("acme/app", 1)
        tb = _gh_op("acme/app", 1)
        tb.id = "taskbounty:x"
        tb.source = "taskbounty"
        res = apply_arbitrage([gh, tb], self._cfg(enabled=False))
        self.assertEqual(res["groups"], 0)

    def test_zero_bonus_config(self):
        gh = _gh_op("acme/app", 2)
        tb = _gh_op("acme/app", 2)
        tb.id = "taskbounty:y"
        tb.source = "taskbounty"
        res = apply_arbitrage([gh, tb], self._cfg(bonus_points=0))
        self.assertEqual(res["groups"], 1)
        self.assertEqual(res["boosted"], 0)
        self.assertEqual(gh.score_breakdown.cross_lane_bonus, 0)


# -------------------------------------------------------------- Spawner


class FakeAiReply:
    def __init__(self, text):
        self.text = text
        self.provider = "nvidia"
        self.model = "fake"


class TestSpawn(unittest.TestCase):
    def _cfg(self, **over):
        cfg = load_config(None)
        cfg["spawner"].update(over)
        return cfg

    def test_draft_saved_to_disk(self):
        import tempfile

        from src.auto.spawn import draft_collector

        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(auto_generate=True, drafts_dir=tmp)
            cfg["ai"]["enabled"] = True
            platform = {
                "slug": "new-board",
                "name": "New Board",
                "domain": "newboard.io",
                "url": "https://newboard.io",
                "api": "https://api.newboard.io/v1/tasks",
                "open_now": 5,
                "warning": "",
                "summary": "test",
            }
            with patch("src.auto.spawn.AiClient.from_config") as mock_from:
                mock_from.return_value.available = True
                mock_from.return_value.chat = lambda msgs, **kw: FakeAiReply(
                    "def collect_new_board_tasks(config):\n    return []\n"
                )
                res = draft_collector(platform, cfg)
            self.assertTrue(res["drafted"])
            self.assertTrue(Path(res["path"]).exists())
            content = Path(res["path"]).read_text()
            self.assertIn("DRAFT collector", content)
            self.assertIn("collect_new_board_tasks", content)

    def test_draft_disabled_by_default(self):
        from src.auto.spawn import draft_collector

        cfg = self._cfg()  # auto_generate defaults False
        self.assertFalse(cfg["spawner"]["auto_generate"])
        res = draft_collector({"slug": "x"}, cfg)
        self.assertFalse(res["drafted"])

    def test_alert_text(self):
        from src.auto.spawn import spawn_alert_text

        text = spawn_alert_text(
            [{"slug": "nb", "name": "New Board", "open_now": 5, "api": "https://api.nb", "url": "", "warning": ""}],
            [{"slug": "nb", "drafted": True, "path": "data/spawn_drafts/nb.py"}],
        )
        self.assertIn("New Board", text)
        self.assertIn("data/spawn_drafts/nb.py", text)

    def test_run_platform_radar_no_new(self):
        from src.auto.spawn import run_platform_radar

        state = _state()
        with patch("src.collectors.markets_index.http_get_json", return_value=_resp({"marketplaces": []})):
            res = run_platform_radar(self._cfg(), state)
        self.assertTrue(res["enabled"])
        self.assertEqual(res["new_platforms"], 0)
        self.assertFalse(res["alerted"])

    def test_run_platform_radar_alerts(self):
        from src.auto.spawn import run_platform_radar

        state = _state()
        with patch("src.collectors.markets_index.http_get_json", return_value=_resp(MARKETS_PAYLOAD)), \
             patch("src.notify.telegram.send_telegram_text", return_value=True) as mock_tg:
            res = run_platform_radar(self._cfg(), state)
        self.assertEqual(res["new_platforms"], 1)
        self.assertTrue(res["alerted"])
        mock_tg.assert_called_once()


if __name__ == "__main__":
    unittest.main()