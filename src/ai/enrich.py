from __future__ import annotations

import json
import logging
import re
from typing import Any

from src.ai.client import AiClient, AiError
from src.core.models import Opportunity

log = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You are a senior open-source maintainer and bounty hunter. "
    "You turn a small paid GitHub issue into a complete, ready-to-execute action pack. "
    "Return ONLY valid JSON with these keys: "
    '"summary" (string, 1-2 sentences: what the issue asks and the fastest win), '
    '"plan" (array of 4-7 short, concrete, ordered steps to finish and merge the fix), '
    '"implementation" (string: exact files/functions likely to change and the concrete change to make), '
    '"claim_draft" (string: short polite comment ready to post on the issue to claim it), '
    '"why_now" (array of up to 3 short strings), '
    '"risks" (array of up to 2 short strings). '
    "Be specific to the issue text. Keep scope minimal. Do not invent facts that are not in the issue."
)


def build_messages(op: Opportunity) -> list[dict[str, str]]:
    context = {
        "title": op.title,
        "repo": op.repo,
        "url": op.url,
        "source": op.source,
        "labels": op.labels,
        "bounty_usd": op.bounty_amount_usd,
        "skill_tags": op.skill_tags,
        "score": op.score,
        "recommended_action": op.recommended_action,
        "body_excerpt": op.body_excerpt,
    }
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "Issue data:\n" + json.dumps(context, ensure_ascii=False) + "\n\nReturn the JSON action pack."},
    ]


def _extract_json(text: str) -> dict[str, Any]:
    raw = text.strip()
    data: Any = None
    # Try the whole reply first; JSON strings can contain markdown fences.
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = None
    if data is None and raw.startswith("```"):
        fence = re.match(r"```(?:json)?\s*(.*?)\s*```\s*$", raw, flags=re.DOTALL | re.IGNORECASE)
        if fence:
            try:
                data = json.loads(fence.group(1).strip())
            except json.JSONDecodeError:
                data = None
    if data is None:
        start = raw.find("{")
        end = raw.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("no JSON object in AI response")
        data = json.loads(raw[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("AI response JSON is not an object")
    return data


def _clean_str_list(value: Any, limit: int) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        text = " ".join(str(item or "").split())
        if text:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def enrich_opportunity(op: Opportunity, client: AiClient) -> bool:
    """Ask the AI to complete the action pack in place. Returns True on success."""
    reply = None
    data: dict[str, Any] | None = None
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            c = client.copy_with(rotate=attempt) if hasattr(client, "copy_with") else client
            reply = c.chat(build_messages(op))
            data = _extract_json(reply.text)
            break
        except (AiError, ValueError, json.JSONDecodeError) as e:
            last_err = e
    if data is None or reply is None:
        log.warning("AI enrichment failed for %s: %s", op.id, last_err)
        return False

    summary = " ".join(str(data.get("summary") or "").split())
    plan = _clean_str_list(data.get("plan"), 8)
    claim = " ".join(str(data.get("claim_draft") or "").split())
    why_now = _clean_str_list(data.get("why_now"), 4)
    risks = _clean_str_list(data.get("risks"), 3)
    implementation = " ".join(str(data.get("implementation") or "").split())

    if summary:
        op.ai_summary = summary[:600]
    op.ai_provider = reply.provider
    op.ai_model = reply.model
    if plan:
        op.plan_draft = plan
    if claim:
        op.claim_draft = claim[:1200]
    if implementation:
        op.implementation_notes = implementation[:1500]
    if why_now:
        op.why_now = list(dict.fromkeys([*why_now, *op.why_now]))[:4]
    if risks:
        op.risks = list(dict.fromkeys([*risks, *op.risks]))[:4]
    return True


def enrich_opportunities(
    opportunities: list[Opportunity],
    config: dict[str, Any],
    *,
    client: AiClient | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Enrich the top actionable opportunities with the free AI model.

    Tries NVIDIA NIM first, then Kilo gateway. Falls back to the rule-based
    action pack when every provider fails. Never raises.
    """
    ai_cfg = config.get("ai", {}) if isinstance(config.get("ai"), dict) else {}
    result: dict[str, Any] = {"enabled": False, "attempted": 0, "enriched": 0, "errors": []}
    if not ai_cfg.get("enabled", True):
        return result

    if client is None:
        client = AiClient.from_config(ai_cfg)
    if not client.available:
        msg = "AI enabled but no provider key found (NVIDIA key in OpenCode auth.json or env NVIDIA_API_KEY; Kilo uses 'anonymous')."
        log.warning(msg)
        result["errors"].append(msg)
        return result

    result["enabled"] = True
    max_n = int(limit if limit is not None else ai_cfg.get("max_enrich_per_run", 3))
    candidates = [op for op in opportunities if op.recommended_action in {"claim_now", "review"}]
    selected = candidates[: max(0, max_n)]

    for op in selected:
        result["attempted"] += 1
        if enrich_opportunity(op, client):
            result["enriched"] += 1
        else:
            result["errors"].append(f"{op.id}: AI enrichment failed; kept rule-based action pack")
    return result
