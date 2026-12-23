#!/usr/bin/env python3
"""Tiny x402 paid-service HTTP server (stdlib only).

Expose it on a public HTTPS URL (tunnel, VPS, container) to sell agent skills
per call in USDC on Base. Every paid call settles to the configured EVM
address; unpaid calls get the standard x402 402 challenge.

Usage:
  python scripts/x402_server.py --port 8402
  # then: curl http://127.0.0.1:8402/services
"""

from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.core.config import load_config
from src.services.x402 import SERVICES, handle_request, public_catalog

CFG = load_config()


class Handler(BaseHTTPRequestHandler):
    server_version = "BountySniperX402/1.0"

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/health"):
            self._send(200, {"ok": True, "services": len(SERVICES)})
        elif self.path.startswith("/services"):
            self._send(200, {"x402Version": 1, "services": public_catalog()})
        else:
            self._send(404, {"error": "not found", "paths": ["/health", "/services", "POST /v1/<service>"]})

    def do_POST(self) -> None:  # noqa: N802
        parts = [p for p in self.path.split("?", 1)[0].split("/") if p]
        if len(parts) != 2 or parts[0] != "v1":
            self._send(404, {"error": "use POST /v1/<service>"})
            return
        service = parts[1]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            self._send(400, {"error": "invalid JSON body"})
            return
        host = self.headers.get("Host") or "localhost"
        resource = f"https://{host}/v1/{service}"
        status, payload = handle_request(
            service,
            body if isinstance(body, dict) else {},
            dict(self.headers.items()),
            resource,
            CFG,
        )
        self._send(status, payload)

    def log_message(self, fmt: str, *args) -> None:  # keep logs short
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def main() -> int:
    parser = argparse.ArgumentParser(description="x402 paid agent services (USDC on Base)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8402)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"x402 service server on http://{args.host}:{args.port}")
    print("Services:", ", ".join(f"{k} (${v['price_usd']:g})" for k, v in SERVICES.items()))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
