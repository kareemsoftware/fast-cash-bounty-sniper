from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any


@dataclass
class HttpResponse:
    status: int
    data: Any
    headers: dict[str, str]
    url: str


class HttpError(RuntimeError):
    def __init__(self, status: int, url: str, message: str, body: Any = None):
        super().__init__(f"HTTP {status} for {url}: {message}")
        self.status = status
        self.url = url
        self.body = body


def http_get_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 20,
) -> HttpResponse:
    if params:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{query}" if query else url

    req = urllib.request.Request(url, method="GET")
    for k, v in (headers or {}).items():
        req.add_header(k, v)

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
            text = raw.decode(charset, errors="replace")
            data = json.loads(text) if text.strip() else None
            return HttpResponse(
                status=getattr(resp, "status", 200),
                data=data,
                headers={k: v for k, v in resp.headers.items()},
                url=url,
            )
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            body = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            body = raw.decode("utf-8", errors="replace")
        if isinstance(body, dict):
            message = body.get("message") or body.get("error") or str(body)[:200]
        else:
            raw_text = str(body)
            # Avoid dumping HTML pages into logs.
            if "<html" in raw_text.lower():
                message = f"HTML error page ({len(raw_text)} bytes)"
            else:
                message = raw_text[:200]
        raise HttpError(e.code, url, message or "request failed", body=body) from e
    except urllib.error.URLError as e:
        raise HttpError(0, url, f"network error: {e.reason}") from e


def http_post_json(
    url: str,
    *,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    timeout: int = 20,
) -> HttpResponse:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
            text = raw.decode(charset, errors="replace")
            data = json.loads(text) if text.strip() else None
            return HttpResponse(
                status=getattr(resp, "status", 200),
                data=data,
                headers={k: v for k, v in resp.headers.items()},
                url=url,
            )
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            data = raw.decode("utf-8", errors="replace")
        if isinstance(data, dict):
            message = data.get("description") or data.get("message") or data.get("error") or str(data)[:200]
        else:
            raw_text = str(data)
            message = f"HTML error page ({len(raw_text)} bytes)" if "<html" in raw_text.lower() else raw_text[:200]
        raise HttpError(e.code, url, message or "request failed", body=data) from e
    except urllib.error.URLError as e:
        raise HttpError(0, url, f"network error: {e.reason}") from e
