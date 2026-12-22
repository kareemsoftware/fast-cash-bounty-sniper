from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

# Some market APIs sit behind Cloudflare bot rules that reject the stdlib
# "Python-urllib/x.y" User-Agent (error 1010). Send a conventional UA unless
# the caller supplied one.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _apply_headers(req: urllib.request.Request, headers: dict[str, str] | None) -> None:
    has_ua = False
    for k, v in (headers or {}).items():
        req.add_header(k, v)
        if k.lower() == "user-agent":
            has_ua = True
    if not has_ua:
        req.add_header("User-Agent", DEFAULT_USER_AGENT)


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
    retries: int = 3,
) -> HttpResponse:
    if params:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{query}" if query else url

    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, method="GET")
        _apply_headers(req, headers)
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
                if "<html" in raw_text.lower():
                    message = f"HTML error page ({len(raw_text)} bytes)"
                else:
                    message = raw_text[:200]
            err = HttpError(e.code, url, message or "request failed", body=body)
            # Retry on rate limit (429) or server errors (5xx)
            if e.code in {429, 500, 502, 503, 504} and attempt < retries:
                retry_after = 0
                try:
                    retry_after = int(e.headers.get("Retry-After", "0"))
                except (TypeError, ValueError):
                    retry_after = 0
                time.sleep(max(retry_after, 2 ** (attempt - 1)))
                last_error = err
                continue
            raise err
        except urllib.error.URLError as e:
            last_error = HttpError(0, url, f"network error: {e.reason}")
            if attempt < retries:
                time.sleep(2 ** (attempt - 1))
                continue
            raise last_error
    if last_error is not None:
        raise last_error
    raise HttpError(0, url, "request failed after retries")


def http_post_json(
    url: str,
    *,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    timeout: int = 20,
    retries: int = 2,
) -> HttpResponse:
    body = json.dumps(payload).encode("utf-8")
    last_error: HttpError | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        _apply_headers(req, headers)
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
            err = HttpError(e.code, url, message or "request failed", body=data)
            # Retry transient server/rate-limit failures only.
            if e.code in {429, 502, 503, 504} and attempt < retries:
                retry_after = 0
                try:
                    retry_after = int(e.headers.get("Retry-After", "0"))
                except (TypeError, ValueError):
                    retry_after = 0
                time.sleep(min(max(retry_after, 2 ** (attempt - 1)), 15))
                last_error = err
                continue
            raise err from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            reason = getattr(e, "reason", e)
            last_error = HttpError(0, url, f"network error: {reason}")
            if attempt < retries:
                time.sleep(2 ** (attempt - 1))
                continue
            raise last_error from e
    if last_error is not None:
        raise last_error
    raise HttpError(0, url, "request failed after retries")
