from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.core.http import HttpError, http_post_json

log = logging.getLogger(__name__)

DEFAULT_OPENCODE_AUTH_PATH = Path("~/.local/share/opencode/auth.json")
DEFAULT_OPENCODE_CONFIG_PATH = Path("~/.config/opencode/opencode.jsonc")

# Free providers. Kilo's gateway allows unauthenticated access to `:free` models,
# so the literal "anonymous" token is enough. NVIDIA NIM needs the free API key.
PROVIDER_DEFAULTS: dict[str, dict[str, str]] = {
    "nvidia": {
        "base_url": "https://integrate.api.nvidia.com/v1",
        "model": "qwen/qwen4-35b-a3b",
        # Qwen reasoning models burn the whole max_tokens budget on internal
        # reasoning and return empty content (finish_reason=length). Verified
        # live 2026-12-22: disabling thinking makes responses instant.
        "extra": {"chat_template_kwargs": {"enable_thinking": False}},
    },
    "kilo": {
        "base_url": "https://ai-gateway.kilo.ai/api/v1",
        "model": "nvidia/nemotron-3.5-lightning:free",
        "api_key": "anonymous",
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "model": "nvidia/nemotron-3.5-lightning:free",
    },
}

# Max output tokens each provider accepts (from OpenCode's model catalog).
PROVIDER_MAX_OUTPUT: dict[str, int] = {
    "nvidia": 8192,
    "kilo": 65536,
    "openrouter": 16384,
}

# Floor budget for providers whose reasoning cannot be disabled: the model
# spends part of max_tokens on reasoning_content before emitting any answer,
# so a small budget yields empty content (finish_reason=length). Kilo's
# gateway ignores chat_template_kwargs, so give it reasoning headroom.
PROVIDER_MIN_BUDGET: dict[str, int] = {
    "kilo": 32768,
}

# Per-provider request timeout ceiling (seconds). NVIDIA sometimes hangs until
# the read timeout and starves the fallback providers; capping it early lets
# Kilo/OpenRouter answer inside the same opportunity budget.
PROVIDER_TIMEOUT_HINT: dict[str, int] = {
    "nvidia": 70,
    "kilo": 180,
    "openrouter": 90,
}


class AiError(RuntimeError):
    pass


@dataclass
class AiReply:
    text: str
    provider: str
    model: str


def _strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments and trailing commas from JSONC."""
    out_lines: list[str] = []
    in_block = False
    for line in text.splitlines():
        if in_block:
            end = line.find("*/")
            if end == -1:
                continue
            line = line[end + 2 :]
            in_block = False
        # Remove line comment only when // is outside a string.
        result: list[str] = []
        in_string = False
        escaped = False
        i = 0
        while i < len(line):
            ch = line[i]
            if in_string:
                result.append(ch)
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                i += 1
                continue
            if ch == '"':
                in_string = True
                result.append(ch)
                i += 1
                continue
            if ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
                break
            if ch == "/" and i + 1 < len(line) and line[i + 1] == "*":
                rest = line[i + 2 :]
                end = rest.find("*/")
                if end == -1:
                    in_block = True
                    break
                i += 2 + end + 2
                continue
            result.append(ch)
            i += 1
        out_lines.append("".join(result))
    cleaned = "\n".join(out_lines)
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    return cleaned


def _read_opencode_config(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(_strip_jsonc(raw))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _read_opencode_auth(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _resolve_secret_ref(value: Any) -> str:
    """Resolve `{file:/path}` references used by OpenCode configs."""
    text = str(value or "").strip()
    m = re.fullmatch(r"\{file:([^}]+)\}", text)
    if m:
        try:
            return Path(m.group(1)).expanduser().read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return text


def _provider_from_opencode(name: str, opencode_cfg: dict[str, Any]) -> dict[str, Any]:
    providers = opencode_cfg.get("provider")
    if not isinstance(providers, dict):
        return {}
    entry = providers.get(name)
    return entry if isinstance(entry, dict) else {}


def resolve_provider_config(
    name: str,
    ai_cfg: dict[str, Any] | None = None,
    *,
    auth_path: Path | None = None,
    opencode_config_path: Path | None = None,
) -> dict[str, str]:
    """Return effective {base_url, model, api_key} for a provider.

    API keys are read from, in order: environment, OpenCode auth.json,
    OpenCode opencode.jsonc provider options.
    """
    ai_cfg = ai_cfg or {}
    defaults = PROVIDER_DEFAULTS.get(name)
    if defaults is None:
        return {}

    opencode_cfg = _read_opencode_config((opencode_config_path or DEFAULT_OPENCODE_CONFIG_PATH).expanduser())
    oc = _provider_from_opencode(name, opencode_cfg)
    oc_options = oc.get("options") if isinstance(oc.get("options"), dict) else {}
    providers_cfg = ai_cfg.get("providers") if isinstance(ai_cfg.get("providers"), dict) else {}
    user_cfg = providers_cfg.get(name) if isinstance(providers_cfg.get(name), dict) else {}

    base_url = (
        str(user_cfg.get("base_url") or oc_options.get("baseURL") or defaults.get("base_url") or "").rstrip("/")
    )
    model = str(user_cfg.get("model") or defaults.get("model") or "")

    env_names = {
        "nvidia": ["NVIDIA_API_KEY", "NIM_API_KEY", "NGC_API_KEY"],
        "kilo": ["KILO_API_KEY", "KILOCODE_API_KEY"],
        "openrouter": ["OPENROUTER_API_KEY"],
    }.get(name, [])
    api_key = ""
    for env_name in env_names:
        value = os.getenv(env_name, "").strip()
        if value:
            api_key = value
            break

    if not api_key:
        auth = _read_opencode_auth((auth_path or DEFAULT_OPENCODE_AUTH_PATH).expanduser())
        entry = auth.get(name)
        if isinstance(entry, dict):
            api_key = str(entry.get("key") or "").strip()

    if not api_key and oc_options.get("apiKey"):
        api_key = _resolve_secret_ref(oc_options.get("apiKey"))

    if not api_key and user_cfg.get("api_key"):
        api_key = _resolve_secret_ref(user_cfg.get("api_key"))

    if not api_key:
        api_key = defaults.get("api_key", "")

    extra = defaults.get("extra")
    return {
        "base_url": base_url,
        "model": model,
        "api_key": api_key,
        "extra": dict(extra) if isinstance(extra, dict) else {},
    }


@dataclass
class ProviderTarget:
    name: str
    base_url: str
    model: str
    api_key: str
    extra: dict = field(default_factory=dict)


def build_provider_targets(
    ai_cfg: dict[str, Any] | None = None,
    *,
    auth_path: Path | None = None,
    opencode_config_path: Path | None = None,
) -> list[ProviderTarget]:
    ai_cfg = ai_cfg or {}
    order = ai_cfg.get("providers_order") or ai_cfg.get("provider_order") or ["nvidia", "kilo"]
    if isinstance(order, str):
        order = [order]
    targets: list[ProviderTarget] = []
    for name in order:
        name = str(name).strip().lower()
        if name not in PROVIDER_DEFAULTS:
            continue
        resolved = resolve_provider_config(
            name,
            ai_cfg,
            auth_path=auth_path,
            opencode_config_path=opencode_config_path,
        )
        if not resolved or not resolved.get("api_key"):
            log.info("AI provider %s has no API key; skipping", name)
            continue
        targets.append(
            ProviderTarget(
                name=name,
                base_url=resolved["base_url"],
                model=resolved["model"],
                api_key=resolved["api_key"],
                extra=resolved.get("extra") or {},
            )
        )
    return targets


class AiClient:
    def __init__(self, targets: list[ProviderTarget], *, timeout: int = 120, max_tokens: int = 2048, temperature: float | None = 0.2):
        self.targets = targets
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.temperature = temperature

    @classmethod
    def from_config(
        cls,
        ai_cfg: dict[str, Any] | None = None,
        *,
        auth_path: Path | None = None,
        opencode_config_path: Path | None = None,
    ) -> "AiClient":
        ai_cfg = ai_cfg or {}
        targets = build_provider_targets(
            ai_cfg,
            auth_path=auth_path,
            opencode_config_path=opencode_config_path,
        )
        return cls(
            targets,
            timeout=int(ai_cfg.get("timeout", 120)),
            max_tokens=int(ai_cfg.get("max_tokens", 2048)),
            temperature=ai_cfg.get("temperature", 0.2),
        )

    @property
    def available(self) -> bool:
        return bool(self.targets)

    def copy_with(self, *, max_tokens: int | None = None, timeout: int | None = None, rotate: int = 0) -> "AiClient":
        targets = self.targets
        if rotate and targets:
            k = rotate % len(targets)
            targets = targets[k:] + targets[:k]
        return AiClient(
            list(targets),
            timeout=timeout or self.timeout,
            max_tokens=max_tokens or self.max_tokens,
            temperature=self.temperature,
        )

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int | None = None,
        deadline: float | None = None,
    ) -> AiReply:
        if not self.targets:
            raise AiError("No AI provider is configured with a usable key.")

        errors: list[str] = []
        for target in self.targets:
            timeout = self.timeout
            hint = PROVIDER_TIMEOUT_HINT.get(target.name)
            if hint:
                timeout = min(timeout, hint)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 5:
                    errors.append(f"{target.name}: skipped (deadline)")
                    continue
                timeout = max(10, min(timeout, int(remaining)))
            budget = max_tokens or self.max_tokens
            cap = PROVIDER_MAX_OUTPUT.get(target.name)
            if cap:
                budget = min(budget, cap)
            floor = PROVIDER_MIN_BUDGET.get(target.name, 0)
            if floor and cap:
                budget = max(budget, min(floor, cap))
            payload: dict[str, Any] = {
                "model": target.model,
                "messages": messages,
                "max_tokens": budget,
                "stream": False,
            }
            if target.extra:
                payload.update(target.extra)
            if self.temperature is not None:
                payload["temperature"] = self.temperature
            try:
                resp = http_post_json(
                    f"{target.base_url}/chat/completions",
                    payload=payload,
                    headers={"Authorization": f"Bearer {target.api_key}"},
                    timeout=timeout,
                )
                data = resp.data or {}
                choices = data.get("choices") or []
                choice = choices[0] if choices else {}
                message = choice.get("message") or {}
                content = (message.get("content") or "").strip()
                if not content:
                    # Reasoning models can burn the whole budget on reasoning_content
                    # and return empty content. Treat that as a failure so the next
                    # provider (Kilo) gets a chance.
                    reason = choice.get("finish_reason") or "empty"
                    raise AiError(f"empty response content (finish_reason={reason})")
                return AiReply(text=content, provider=target.name, model=target.model)
            except Exception as e:  # network timeout, HTTP, JSON shape, empty content...
                log.warning("AI provider %s (%s) failed: %s", target.name, target.model, e)
                errors.append(f"{target.name}: {e}")
                continue
        raise AiError("All AI providers failed: " + "; ".join(errors))
