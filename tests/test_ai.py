import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.ai.client import AiClient, AiError, ProviderTarget, resolve_provider_config
from src.ai.enrich import enrich_opportunities, enrich_opportunity, _extract_json
from src.core.config import load_config
from src.core.models import Opportunity
from src.core.http import HttpResponse


def _op() -> Opportunity:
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
        score=90,
        recommended_action="claim_now",
        body_excerpt="README install command typo.",
    )


class ResolveConfigTests(unittest.TestCase):
    def test_reads_nvidia_key_from_opencode_auth(self):
        with tempfile.TemporaryDirectory() as tmp:
            auth = Path(tmp) / "auth.json"
            auth.write_text(json.dumps({"nvidia": {"type": "api", "key": "nvapi-test"}}))
            cfg = Path(tmp) / "opencode.jsonc"
            cfg.write_text('{\n // comment\n "provider": {"nvidia": {"options": {"baseURL": "https://x/v1"}}}\n}')
            with patch.dict(os.environ, {}, clear=True):
                resolved = resolve_provider_config("nvidia", {}, auth_path=auth, opencode_config_path=cfg)
        self.assertEqual(resolved["api_key"], "nvapi-test")
        self.assertEqual(resolved["base_url"], "https://x/v1")
        self.assertEqual(resolved["model"], "qwen/qwen4-35b-a3b")

    def test_kilo_uses_anonymous(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "missing.json"
            with patch.dict(os.environ, {}, clear=True):
                resolved = resolve_provider_config("kilo", {}, auth_path=empty, opencode_config_path=empty)
        self.assertEqual(resolved["api_key"], "anonymous")
        self.assertIn("kilo.ai", resolved["base_url"])

    def test_env_overrides_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            auth = Path(tmp) / "auth.json"
            auth.write_text(json.dumps({"nvidia": {"key": "from-file"}}))
            with patch.dict(os.environ, {"NVIDIA_API_KEY": "from-env"}, clear=True):
                resolved = resolve_provider_config("nvidia", {}, auth_path=auth, opencode_config_path=auth)
        self.assertEqual(resolved["api_key"], "from-env")


class ClientTests(unittest.TestCase):
    def test_falls_back_to_second_provider(self):
        client = AiClient(
            [
                ProviderTarget("nvidia", "https://a/v1", "m1", "k1"),
                ProviderTarget("kilo", "https://b/v1", "m2", "anonymous"),
            ]
        )
        calls = []

        def fake_post(url, **kwargs):
            calls.append(url)
            if "a/v1" in url:
                raise AiError("boom")
            return HttpResponse(200, {"choices": [{"message": {"content": "hello"}}]}, {}, url)

        with patch("src.ai.client.http_post_json", side_effect=fake_post):
            reply = client.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(reply.provider, "kilo")
        self.assertEqual(reply.text, "hello")
        self.assertEqual(len(calls), 2)

    def test_nvidia_payload_disables_reasoning(self):
        client = AiClient([ProviderTarget("nvidia", "https://a/v1", "m1", "k1", extra={"chat_template_kwargs": {"enable_thinking": False}})])
        seen = {}

        def fake_post(url, **kwargs):
            seen.update(kwargs.get("payload") or {})
            return HttpResponse(200, {"choices": [{"message": {"content": "ok"}}]}, {}, url)

        with patch("src.ai.client.http_post_json", side_effect=fake_post):
            client.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(seen.get("chat_template_kwargs"), {"enable_thinking": False})

    def test_kilo_budget_gets_reasoning_floor(self):
        client = AiClient([ProviderTarget("kilo", "https://b/v1", "m2", "anonymous")])
        seen = {}

        def fake_post(url, **kwargs):
            seen.update(kwargs.get("payload") or {})
            return HttpResponse(200, {"choices": [{"message": {"content": "ok"}}]}, {}, url)

        with patch("src.ai.client.http_post_json", side_effect=fake_post):
            client.chat([{"role": "user", "content": "hi"}], max_tokens=4096)
        # Kilo's reasoning models need headroom above the requested budget.
        self.assertEqual(seen.get("max_tokens"), 32768)

    def test_resolve_provider_config_carries_extra(self):
        from src.ai.client import resolve_provider_config

        cfg = resolve_provider_config("nvidia", {}, auth_path=Path("/nonexistent"), opencode_config_path=Path("/nonexistent"))
        self.assertEqual(cfg.get("extra"), {"chat_template_kwargs": {"enable_thinking": False}})


class EnrichTests(unittest.TestCase):
    def test_extract_json_from_fence(self):
        data = _extract_json('```json\n{"summary": "ok", "plan": ["a"]}\n```')
        self.assertEqual(data["summary"], "ok")

    def test_extract_json_keeps_nested_code_fences(self):
        payload = {"summary": "ok", "files": [{"path": "README.md", "content": "```\npip install\n```\n"}]}
        data = _extract_json(json.dumps(payload))
        self.assertEqual(data["files"][0]["content"], "```\npip install\n```\n")

    def test_enrich_fills_action_pack(self):
        client = AiClient([ProviderTarget("nvidia", "https://a/v1", "qwen", "k")])
        ai_json = {
            "summary": "One-line typo fix in README.",
            "plan": ["Read README", "Fix command", "Open PR"],
            "implementation": "README.md: change `pip instll` to `pip install`.",
            "claim_draft": "I can fix this typo now.",
            "why_now": ["Trivial scope"],
            "risks": ["Check branch"],
        }
        resp = HttpResponse(200, {"choices": [{"message": {"content": json.dumps(ai_json)}}]}, {}, "u")
        op = _op()
        with patch("src.ai.client.http_post_json", return_value=resp):
            ok = enrich_opportunity(op, client)
        self.assertTrue(ok)
        self.assertEqual(op.ai_provider, "nvidia")
        self.assertEqual(op.plan_draft, ["Read README", "Fix command", "Open PR"])
        self.assertEqual(op.claim_draft, "I can fix this typo now.")
        self.assertIn("README.md", op.implementation_notes)

    def test_enrich_keeps_rule_pack_on_failure(self):
        client = AiClient([ProviderTarget("nvidia", "https://a/v1", "qwen", "k")])
        op = _op()
        op.plan_draft = ["rule step"]
        with patch("src.ai.client.http_post_json", side_effect=AiError("down")):
            ok = enrich_opportunity(op, client)
        self.assertFalse(ok)
        self.assertEqual(op.plan_draft, ["rule step"])

    def test_enrich_disabled(self):
        config = load_config("config/config.example.toml")
        config["ai"]["enabled"] = False
        result = enrich_opportunities([_op()], config)
        self.assertFalse(result["enabled"])
        self.assertEqual(result["enriched"], 0)


if __name__ == "__main__":
    unittest.main()
