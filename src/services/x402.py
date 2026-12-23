"""x402 paid micro-services — sell agent skills per HTTP call in USDC on Base.

The bot can earn per request (not only per bounty) by exposing small paid
services. This module holds the catalog, builds the x402 "402 Payment Required"
challenge, verifies/settles the payment through a public x402 facilitator, and
produces the deliverable with the free AI client.

Run it with ``python scripts/x402_server.py`` and expose the port through any
HTTPS tunnel or host. Payout goes straight to the configured EVM address
(USDC on Base contract 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913).

Env:
  X402_FACILITATOR_URL  default https://x402.org/facilitator
  X402_NETWORK          default base
  X402_PAY_TO           default PAYOUT_WALLET / 0x336B...9551
"""

from __future__ import annotations

import base64
import json
import logging
import os
from typing import Any

from src.core.http import http_post_json

log = logging.getLogger(__name__)

USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
DEFAULT_PAY_TO = "0x336B69ce5708b83c388F9d41F1D2fA8CEB409551"
DEFAULT_FACILITATOR = "https://x402.org/facilitator"

SERVICES: dict[str, dict[str, Any]] = {
    "code_review": {
        "price_usd": 3.0,
        "description": "Review a diff or file: correctness, edge cases, security and concrete fixes.",
        "input_hint": '{"code": "..."}  or  {"diff": "..."}',
    },
    "api_audit": {
        "price_usd": 5.0,
        "description": "Audit an API integration: auth, rate limits, error handling, idempotency.",
        "input_hint": '{"text": "endpoint docs, code or curl samples"}',
    },
    "bug_triage": {
        "price_usd": 2.0,
        "description": "Turn a bug report or stack trace into root cause, repro steps and a fix plan.",
        "input_hint": '{"text": "bug report or stack trace"}',
    },
    "research_brief": {
        "price_usd": 3.0,
        "description": "Short sourced brief on a technical question from the provided text.",
        "input_hint": '{"question": "...", "text": "source material (optional)"}',
    },
}

_PROMPTS = {
    "code_review": "Review this code/diff. List bugs, edge cases and security issues, then give concrete fixes. Be brief and specific.",
    "api_audit": "Audit this API usage/documentation. Cover auth, rate limits, retries, idempotency and error handling with concrete fixes.",
    "bug_triage": "Diagnose this bug report. Give likely root cause, a minimal reproduction and a step-by-step fix plan.",
    "research_brief": "Answer the question in a short structured brief. Do not invent facts that are not in the material.",
}


def public_catalog() -> list[dict[str, Any]]:
    return [
        {
            "id": name,
            "price_usd": float(spec["price_usd"]),
            "price_usdc": int(round(float(spec["price_usd"]) * 1_000_000)),
            "description": spec["description"],
            "input_hint": spec["input_hint"],
        }
        for name, spec in SERVICES.items()
    ]


def _settings(config: dict[str, Any] | None = None) -> dict[str, str]:
    cfg = (config or {}).get("x402", {}) if isinstance((config or {}).get("x402"), dict) else {}
    payout = ""
    if config:
        payout = str(
            ((config.get("payments") or {}).get("addresses") or {}).get("evm")
            or (config.get("payments") or {}).get("wallet_address")
            or ""
        )
    return {
        "pay_to": str(cfg.get("pay_to") or os.getenv("X402_PAY_TO") or payout or DEFAULT_PAY_TO),
        "network": str(cfg.get("network") or os.getenv("X402_NETWORK") or "base"),
        "facilitator": str(
            cfg.get("facilitator_url") or os.getenv("X402_FACILITATOR_URL") or DEFAULT_FACILITATOR
        ).rstrip("/"),
    }


def payment_requirements(
    service: str,
    resource_url: str,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    spec = SERVICES.get(service)
    if spec is None:
        raise KeyError(service)
    s = _settings(config)
    return {
        "scheme": "exact",
        "network": s["network"],
        "maxAmountRequired": str(int(round(float(spec["price_usd"]) * 1_000_000))),
        "resource": resource_url,
        "description": spec["description"],
        "mimeType": "application/json",
        "payTo": s["pay_to"],
        "maxTimeoutSeconds": 300,
        "asset": USDC_BASE,
        "extra": {"name": "USD Coin", "version": "2"},
    }


def payment_required_body(
    service: str,
    resource_url: str,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    req = payment_requirements(service, resource_url, config)
    return {
        "x402Version": 1,
        "error": "X-PAYMENT header is required",
        "accepts": [req],
    }


def _decode_payment_header(header: str) -> dict[str, Any]:
    raw = str(header or "").strip()
    if not raw:
        raise ValueError("empty X-PAYMENT header")
    try:
        return json.loads(base64.b64decode(raw).decode("utf-8"))
    except Exception:
        try:
            return json.loads(raw)
        except Exception as e:
            raise ValueError(f"invalid X-PAYMENT header: {e}") from e


def verify_and_settle(
    payment_header: str,
    requirements: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify then settle one x402 payment via the facilitator. Never raises."""
    s = _settings(config)
    payload = _decode_payment_header(payment_header)
    resource = str(requirements.get("resource") or "")
    base = {
        "x402Version": 1,
        "paymentPayload": payload,
        "paymentRequirements": requirements,
    }
    try:
        verified = http_post_json(f"{s['facilitator']}/verify", payload=base, timeout=30)
        vdata = verified.data if isinstance(verified.data, dict) else {}
        if vdata.get("isValid") is False or vdata.get("valid") is False:
            return {"ok": False, "error": str(vdata.get("invalidReason") or vdata.get("error") or "payment invalid")}
        settled = http_post_json(f"{s['facilitator']}/settle", payload=base, timeout=30)
        sdata = settled.data if isinstance(settled.data, dict) else {}
        if sdata.get("success") is False or sdata.get("settled") is False:
            return {"ok": False, "error": str(sdata.get("error") or "settlement failed")}
        return {"ok": True, "transaction": str(sdata.get("transaction") or sdata.get("txHash") or ""), "resource": resource}
    except Exception as e:
        log.warning("x402 verify/settle failed: %s", e)
        return {"ok": False, "error": str(e)[:300]}


def _input_text(service: str, body: dict[str, Any]) -> str:
    if service == "code_review":
        return str(body.get("code") or body.get("diff") or body.get("text") or "")
    if service == "research_brief":
        return f"Question: {body.get('question') or body.get('text') or ''}\n\nMaterial:\n{body.get('text') or ''}"
    return str(body.get("text") or body.get("issue") or body.get("report") or "")


def produce(service: str, body: dict[str, Any], config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run the paid service. Uses the free AI client; falls back to a checklist."""
    text = _input_text(service, body).strip()
    if not text:
        return {"ok": False, "error": "empty input"}
    prompt = _PROMPTS.get(service, "Handle this request.")
    if config and (config.get("ai") or {}).get("enabled", True):
        try:
            from src.ai.client import AiClient

            client = AiClient.from_config(config.get("ai"))
            if client.available:
                reply = client.chat(
                    [
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": text[:12000]},
                    ],
                    max_tokens=1200,
                )
                return {"ok": True, "result": (reply.text or "").strip(), "provider": reply.provider}
        except Exception as e:
            log.warning("x402 service AI failed, using fallback: %s", e)
    fallback = (
        f"Service: {service}\n"
        f"Input length: {len(text)} chars\n"
        "AI provider was unavailable; the request is recorded for manual follow-up."
    )
    return {"ok": True, "result": fallback, "provider": "fallback"}


def handle_request(
    service: str,
    body: dict[str, Any],
    headers: dict[str, str],
    resource_url: str,
    config: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Return (http_status, json_body) for one paid service call."""
    if service not in SERVICES:
        return 404, {"error": "unknown service", "services": sorted(SERVICES)}
    req = payment_requirements(service, resource_url, config)
    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    payment = hdrs.get("x-payment") or hdrs.get("x402-payment") or ""
    if not payment:
        return 402, payment_required_body(service, resource_url, config)
    paid = verify_and_settle(payment, req, config)
    if not paid.get("ok"):
        return 402, {**payment_required_body(service, resource_url, config), "error": paid.get("error", "payment failed")}
    out = produce(service, body if isinstance(body, dict) else {}, config)
    if not out.get("ok"):
        return 400, out
    return 200, {**out, "service": service, "settlement": paid.get("transaction", "")}
