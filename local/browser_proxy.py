#!/usr/bin/env python3
"""Loopback browser proxy for one emulated Function URL.

The harness runs two copies of this stdlib-only proxy as Compose
services (staging on 127.0.0.1:8000, production on 127.0.0.1:8001).
Each forwards to Floci on the Compose network and injects the headers
a real Function URL front door would provide: the Function URL host
in ``Host`` (Floci routes by it, Django's ALLOWED_HOSTS expects it)
and ``X-Forwarded-Proto: https`` (Django's secure cookies, SSL
redirect, and CSRF origin checks expect HTTPS termination). Origin
and Referer are rewritten to the emulated HTTPS origin for the same
CSRF reason. This is a manual-testing convenience only; it is never
part of the deploy path.
"""

from __future__ import annotations

import http.client
import http.server
import os
import sys
import urllib.parse

TARGET_HOST_HEADER = os.environ.get("FLOCI_FUNCTION_HOST", "")
TARGET_CONNECT_HOST = os.environ.get("FLOCI_PROXY_TARGET_HOST", "floci")
TARGET_CONNECT_PORT = int(os.environ.get("FLOCI_PROXY_TARGET_PORT", "4566"))
LISTEN_PORT = int(os.environ.get("FLOCI_PROXY_LISTEN_PORT", "8000"))

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FlociHarnessProxy/1.0"

    def log_message(self, format: str, *args: object) -> None:
        sys.stderr.write(
            "%s - %s\n" % (self.address_string(), format % args)
        )

    def _read_body(self) -> bytes:
        if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
            chunks: list[bytes] = []
            while True:
                size_line = self.rfile.readline(65536).strip()
                size = int(size_line.split(b";", 1)[0] or b"0", 16)
                if size == 0:
                    # Consume trailers up to the blank line.
                    while self.rfile.readline(65536) not in (b"\r\n", b"\n", b""):
                        pass
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline(65536)  # trailing CRLF
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _forward(self) -> None:
        if not TARGET_HOST_HEADER:
            self.send_error(502, "FLOCI_FUNCTION_HOST is not configured")
            return
        body = self._read_body()
        emulated_origin = f"https://{TARGET_HOST_HEADER}"
        headers: dict[str, str] = {}
        for name, value in self.headers.items():
            lowered = name.lower()
            if lowered in HOP_BY_HOP or lowered in {"host", "content-length"}:
                continue
            if lowered == "origin":
                value = emulated_origin
            elif lowered == "referer":
                parsed = urllib.parse.urlparse(value)
                value = emulated_origin + (parsed.path or "/")
                if parsed.query:
                    value += "?" + parsed.query
            headers[name] = value
        headers["Host"] = f"{TARGET_HOST_HEADER}:{TARGET_CONNECT_PORT}"
        headers["X-Forwarded-Proto"] = "https"
        headers["X-Forwarded-Host"] = TARGET_HOST_HEADER
        if body or self.command in {"POST", "PUT", "PATCH"}:
            headers["Content-Length"] = str(len(body))

        connection = http.client.HTTPConnection(
            TARGET_CONNECT_HOST, TARGET_CONNECT_PORT, timeout=60
        )
        try:
            connection.request(
                self.command, self.path, body=body or None, headers=headers
            )
            response = connection.getresponse()
            payload = response.read()
        except OSError as error:
            self.send_error(502, f"Floci proxy target unreachable: {error}")
            return
        finally:
            connection.close()

        self.send_response(response.status, response.reason)
        for name, value in response.getheaders():
            lowered = name.lower()
            if lowered in HOP_BY_HOP or lowered == "content-length":
                continue
            if lowered == "location":
                value = self._rewrite_location(value)
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _rewrite_location(self, value: str) -> str:
        """Keep redirects on the loopback proxy origin."""
        parsed = urllib.parse.urlparse(value)
        if parsed.hostname in {TARGET_HOST_HEADER, TARGET_CONNECT_HOST}:
            rewritten = parsed.path or "/"
            if parsed.query:
                rewritten += "?" + parsed.query
            return rewritten
        return value

    do_GET = _forward
    do_POST = _forward
    do_PUT = _forward
    do_PATCH = _forward
    do_DELETE = _forward
    do_HEAD = _forward
    do_OPTIONS = _forward


def main() -> int:
    server = http.server.ThreadingHTTPServer(
        ("0.0.0.0", LISTEN_PORT), ProxyHandler
    )
    print(
        f"browser proxy listening on {LISTEN_PORT}, forwarding to "
        f"{TARGET_CONNECT_HOST}:{TARGET_CONNECT_PORT} with Host "
        f"{TARGET_HOST_HEADER}:{TARGET_CONNECT_PORT}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
