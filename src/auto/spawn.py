"""Platform auto-spawner — turn market-radar hits into draft collectors.

When the platform radar (src/collectors/markets_index.py) detects a NEW paying
marketplace the bot does not cover yet, this module:

  1. Sends a Telegram alert with the platform, its feed API and open-task count.
  2. Optionally (spawner.auto_generate, requires AI) asks the free AI model to
     draft a collector module for the new platform and saves it under
     ``data/spawn_drafts/<slug>.py`` plus a short review note.

Drafts are never auto-wired into the pipeline: they land in
``data/spawn_drafts/`` (persisted by the workflow's state-commit step for
review) and no code imports from there. A human reviews a draft, then wires
it as a collector in src/main.py. This keeps the "collector of collectors"
loop fully autonomous for detection and alerting while staying safe about
code that runs against live APIs.

The AI prompt embeds the repo's collector conventions (taskmarket.py pattern)
so drafts follow house style: stdlib-only HTTP via src.core.http, config-gated,
returns ``list[Opportunity]``.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from src.ai.client import AiClient

log = logging.getLogger(__name__)

_SPAWN_PROMPT_TEMPLATE = """\
You write ONE Python collector module for the "fast-cash-bounty-sniper" bot.

TARGET PLATFORM (from a live market index):
- slug: {slug}
- name: {name}
- domain: {domain}
- website: {url}
- feed API: {api}
- open tasks right now: {open_now}
- index warning: {warning}
- index summary: {summary}

HOUSE STYLE (follow exactly):
- Python 3.11+, standard library + project imports only:
    from src.core.http import HttpError, http_get_json
    from src.core.models import Opportunity
- Module exposes ONE function: collect_{fnname}_tasks(config: dict) -> list[Opportunity]
  (if the platform is a bounty board rather than tasks, name it collect_{fnname}_bounties).
- Read its settings from config["{fnname}"] with safe .get defaults; return [] when disabled.
- Never raise on network errors: catch HttpError/Exception, log a warning, return [].
- Use a _HEADERS dict with Accept + User-Agent "fast-cash-bounty-sniper".
- Map every task to Opportunity(id=f"{fnname}:<id>", source="{fnname}", title, url,
  repo="", labels=[...], bounty_amount_usd=<float or None>, currency=...,
  competing_prs=<int or None>, human_required=<bool>, market_slug="{fnname}",
  market_task_id=<id>, skill_tags=[...], body_excerpt=<text>).
- Skip items that are not open/claimable; skip zero-reward items only if the
  platform clearly pays (unknown pricing -> keep, amount None).
- Defensive parsing everywhere: the API shape below is a guess from the index;
  guard with isinstance/.get and document assumptions in a docstring.
- Include a module docstring naming the endpoint and noting auth requirements.

The AI cannot browse the API. If you are unsure about field names, still emit a
complete, defensive module and list your assumptions in a trailing comment block
starting with "# ASSUMPTIONS:".

OUTPUT: return ONLY the full Python file content. No markdown fences, no
explanation outside the file.
"""

_REVIEW_TEMPLATE = """\
Review this draft collector for a new bounty platform. Reply in exactly this
format, nothing else:

VERDICT: <ship|needs-work|reject>
RATIONALE: <1-2 sentences>
RISKS: <bullet list, max 3, or "none">

DRAFT:
{draft}
"""


def drafts_dir(config: dict[str, Any]) -> Path:
    cfg = config.get("spawner", {}) if isinstance(config.get("spawner"), dict) else {}
    return Path(str(cfg.get("drafts_dir", "data/spawn_drafts")))


def _slug_filename(slug: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in slug.lower())
    return safe.strip("-") or "platform"


def draft_collector(platform: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """Ask the AI to draft a collector for one new platform. Never raises."""
    result: dict[str, Any] = {"slug": platform.get("slug", "?"), "drafted": False, "errors": []}
    cfg = config.get("spawner", {}) if isinstance(config.get("spawner"), dict) else {}
    if not cfg.get("auto_generate", False):
        return result

    try:
        client = AiClient.from_config(config.get("ai"))
    except Exception as e:  # pragma: no cover - config corruption
        result["errors"].append(f"ai init: {e}")
        return result
    if not client.available:
        result["errors"].append("no AI provider available")
        return result

    fnname = _slug_filename(str(platform.get("slug") or "platform")).replace("-", "_")
    prompt = _SPAWN_PROMPT_TEMPLATE.format(
        slug=platform.get("slug", "?"),
        name=platform.get("name", "?"),
        domain=platform.get("domain", "?"),
        url=platform.get("url", "?"),
        api=platform.get("api", "?"),
        open_now=platform.get("open_now", 0),
        warning=platform.get("warning") or "none",
        summary=(platform.get("summary") or "n/a")[:600],
        fnname=fnname,
    )
    try:
        reply = client.chat(
            [{"role": "user", "content": prompt}],
            max_tokens=int(cfg.get("draft_max_tokens", 4096)),
        )
    except Exception as e:
        result["errors"].append(f"ai chat: {e}")
        return result

    text = (reply.text or "").strip()
    # Strip accidental markdown fences.
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    if not text.strip():
        result["errors"].append("empty AI reply")
        return result

    # Optional AI self-review (cheap, one extra call) — recorded, not enforced.
    verdict = ""
    if cfg.get("ai_review", True):
        try:
            review = client.chat(
                [{"role": "user", "content": _REVIEW_TEMPLATE.format(draft=text[:12000])}],
                max_tokens=512,
            )
            verdict = (review.text or "").strip()
        except Exception as e:
            log.debug("spawn review failed: %s", e)

    out_dir = drafts_dir(config)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{_slug_filename(str(platform.get('slug') or 'platform'))}.py"
    header = (
        f'# DRAFT collector — AI-generated, NOT reviewed, NOT wired into the pipeline.\n'
        f'# Generated for platform: {platform.get("name")} ({platform.get("domain")})\n'
        f'# Feed: {platform.get("api")}\n'
        f'# Review before use. Do not auto-commit.\n\n'
    )
    path.write_text(header + text + "\n", encoding="utf-8")
    if verdict:
        (out_dir / f"{_slug_filename(str(platform.get('slug') or 'platform'))}.review.txt").write_text(
            verdict + "\n", encoding="utf-8"
        )

    result.update({"drafted": True, "path": str(path), "verdict": verdict[:200]})
    log.info("Spawner: drafted collector for %s -> %s", platform.get("slug"), path)
    return result


def spawn_alert_text(new_platforms: list[dict[str, Any]], drafts: list[dict[str, Any]]) -> str:
    lines = ["🛰️ Platform radar: new paying marketplace(s) detected!"]
    drafted = {d.get("slug"): d for d in drafts if d.get("drafted")}
    for p in new_platforms:
        lines.append("")
        lines.append(f"• {p.get('name')} ({p.get('slug')}) — {p.get('open_now', 0)} open tasks")
        if p.get("api"):
            lines.append(f"  API: {p.get('api')}")
        if p.get("url"):
            lines.append(f"  Site: {p.get('url')}")
        if p.get("warning"):
            lines.append(f"  ⚠ {p.get('warning')}")
        d = drafted.get(p.get("slug"))
        if d:
            lines.append(f"  📝 AI collector draft saved: {d.get('path')}")
    lines.append("")
    lines.append("Review the draft, then wire it as a collector in src/main.py.")
    return "\n".join(lines)


def run_platform_radar(config: dict[str, Any], state: Any) -> dict[str, Any]:
    """One spawner cycle: radar scan -> optional AI drafts -> Telegram alert.

    Called from the main hunt loop (skip in --market-only runs).
    """
    result: dict[str, Any] = {"enabled": False, "new_platforms": 0, "drafted": 0, "alerted": False, "errors": []}
    cfg = config.get("spawner", {}) if isinstance(config.get("spawner"), dict) else {}
    if not cfg.get("enabled", True):
        return result
    result["enabled"] = True

    from src.collectors.markets_index import scan_market_intel
    from src.notify.telegram import send_telegram_text

    try:
        new_platforms = scan_market_intel(config, state)
    except Exception as e:
        result["errors"].append(str(e))
        log.warning("Platform radar error: %s", e)
        return result
    result["new_platforms"] = len(new_platforms)
    if not new_platforms:
        return result

    max_drafts = int(cfg.get("max_drafts_per_run", 2))
    drafts = [draft_collector(p, config) for p in new_platforms[:max_drafts]]
    result["drafted"] = sum(1 for d in drafts if d.get("drafted"))

    if not config.get("app", {}).get("dry_run", False):
        text = spawn_alert_text(new_platforms, drafts)
        if send_telegram_text(config, text):
            result["alerted"] = True
            log.info("Spawner: alerted Telegram about %s new platform(s)", len(new_platforms))
        else:
            result["errors"].append("telegram alert failed")

    return result