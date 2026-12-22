"""Grounded research helper: fetch URLs mentioned in a task brief.

Why: many agent-market tasks ask for checks against real public endpoints or
pages ("verify this documented behavior against the live endpoint"). Feeding the
model a short excerpt of each linked page drastically improves factual accuracy.

Safety:
- only http/https URLs public on the internet (private/loopback/link-local IPs rejected)
- bounded: a few URLs, short timeout, small byte cap, no cookies/auth headers
- content is untrusted data; the work-engine prompt frames it that way
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)

_URL_RE = re.compile(r"https?://[^\s<>\"'`)\]}]+", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_RE = re.compile(r"<(script|style|noscript)\b.*?</\1>", re.IGNORECASE | re.DOTALL)
_MAX_BYTES = 20000
_MAX_CHARS = 3500


def _is_public_host(host: str) -> bool:
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except Exception:
        return False
    if not infos:
        return False
    for family, _type, _proto, _canon, sockaddr in infos:
        addr = sockaddr[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False
        if not ip.is_global:
            return False
    return True


def extract_urls(text: str, *, limit: int = 3) -> list[str]:
    found: list[str] = []
    for match in _URL_RE.finditer(text or ""):
        raw = match.group(0).rstrip(".,;:!?")
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            continue
        if "." not in (parsed.hostname or ""):
            continue
        normalized = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
        if normalized not in found:
            found.append(normalized)
        if len(found) >= limit:
            break
    return found


def _clean(body: str, content_type: str) -> str:
    if "html" in content_type.lower() or "<html" in body[:500].lower():
        body = _SCRIPT_RE.sub(" ", body)
        body = _TAG_RE.sub(" ", body)
        body = re.sub(r"\s+", " ", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    if len(body) > _MAX_CHARS:
        body = body[:_MAX_CHARS].rstrip() + "\n...[truncated]"
    return body


def fetch_url_excerpt(url: str, *, timeout: int = 8) -> tuple[bool, str]:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False, "unsupported URL"
    if not _is_public_host(parsed.hostname):
        return False, "host is not public"
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; bounty-sniper-research/1.0)", "Accept": "*/*"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            final_host = urllib.parse.urlsplit(response.geturl()).hostname or ""
            if final_host != parsed.hostname and not _is_public_host(final_host):
                return False, "redirected to a non-public host"
            content_type = str(response.headers.get("Content-Type") or "")
            raw = response.read(_MAX_BYTES)
    except Exception as e:
        return False, f"fetch failed: {e}"
    text = raw.decode("utf-8", errors="replace")
    return True, _clean(text, content_type)


def gather_task_evidence(task_text: str, *, max_urls: int = 3) -> str:
    """Return a plain-text block with short excerpts of URLs found in the brief."""
    urls = extract_urls(task_text, limit=max_urls)
    if not urls:
        return ""
    blocks: list[str] = []
    for url in urls:
        ok, content = fetch_url_excerpt(url)
        if ok and content:
            blocks.append(f"URL: {url}\nEXCERPT:\n{content}")
        else:
            blocks.append(f"URL: {url}\nEXCERPT: unavailable ({content})")
    return "\n\n".join(blocks)
