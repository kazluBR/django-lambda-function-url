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

Production additionally points STATIC_URL/MEDIA_URL at an emulated
CloudFront domain, which does not serve anything locally, so the
production proxy (when the harness passes the bucket and CloudFront
host) rewrites those URLs in HTML responses to loopback paths and
serves /static/ and /media/ objects straight from the emulated S3
bucket. That keeps the manual Admin styled and media visible; it
does not prove CloudFront delivery, which only a real deploy does.
Staging statics come from WhiteNoise, but its media storage signs
S3 URLs against the emulator endpoint (http://floci:4566/...),
whose host only resolves on the Compose network, so the staging
proxy rewrites those signed media URLs to loopback paths (query
stripped) and serves /media/ from the emulated bucket the same way.

Floci also corrupts binary multipart bodies in the Function URL
event, so this proxy base64-encodes each file part (marked with an
``X-Floci-Base64: 1`` part header) before forwarding; the harness
entry-point wrapper in the disposable app copy decodes it back to
the original bytes before Django sees the request. That makes real
PNG/JPG Admin uploads work through the browser proxy. It simulates
binary transport only: Floci's own binary handling stays unproven,
and a direct binary curl to Floci is still corrupted.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import http.client
import http.server
import os
import re
import sys
import urllib.parse

TARGET_HOST_HEADER = os.environ.get("FLOCI_FUNCTION_HOST", "")
TARGET_CONNECT_HOST = os.environ.get("FLOCI_PROXY_TARGET_HOST", "floci")
TARGET_CONNECT_PORT = int(os.environ.get("FLOCI_PROXY_TARGET_PORT", "4566"))
LISTEN_PORT = int(os.environ.get("FLOCI_PROXY_LISTEN_PORT", "8000"))
# Emulated S3 bucket holding the objects this proxy serves from
# the bucket instead of forwarding to the Function URL, and which
# path prefixes it serves that way: production serves /static/ and
# /media/ (CloudFront URLs), staging only /media/ (signed emulator
# endpoint URLs; its statics stay on WhiteNoise). CLOUDFRONT_HOST is
# production only: the emulated CloudFront host Django puts in
# STATIC_URL and MEDIA_URL there.
STATIC_BUCKET = os.environ.get("FLOCI_STATIC_BUCKET", "")
BUCKET_PREFIXES = tuple(
    prefix for prefix in
    os.environ.get("FLOCI_PROXY_BUCKET_PREFIXES", "").split(",")
    if prefix
)
CLOUDFRONT_HOST = os.environ.get("FLOCI_CLOUDFRONT_HOST", "").strip("/")

BASE64_PART_HEADER = b"X-Floci-Base64: 1"
# Lambda synchronous payloads cap at 6 MB and base64 expands file
# parts by a third, so keep the original multipart body below this.
MAX_MULTIPART_BODY = 4_500_000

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

def _multipart_boundary(content_type: str) -> bytes | None:
    for parameter in content_type.split(";")[1:]:
        name, separator, value = parameter.partition("=")
        if separator and name.strip().lower() == "boundary":
            boundary = value.strip().strip('"')
            return boundary.encode("ascii", "ignore") or None
    return None


def encode_multipart_file_parts(body: bytes, content_type: str) -> bytes:
    """Base64-encode file parts so Floci text handling preserves them.

    Non-file fields and part order/headers stay byte-identical; each
    encoded file part gains an ``X-Floci-Base64: 1`` header that the
    disposable-copy entry point uses to reconstruct the original
    body. Unparseable bodies are returned unchanged.
    """
    boundary = _multipart_boundary(content_type)
    if not boundary or len(body) > MAX_MULTIPART_BODY:
        return body
    delimiter = b"--" + boundary
    segments = body.split(delimiter)
    if len(segments) < 3 or not segments[-1].startswith(b"--"):
        return body
    changed = False
    for index in range(1, len(segments) - 1):
        segment = segments[index]
        if not segment.startswith(b"\r\n") or not segment.endswith(b"\r\n"):
            return body
        inner = segment[2:-2]
        header_end = inner.find(b"\r\n\r\n")
        if header_end < 0:
            continue
        headers, content = inner[:header_end], inner[header_end + 4:]
        filename = re.search(
            rb'filename\*?=(?:"([^"]*)"|([^;\r\n]*))', headers, re.I
        )
        if not filename or not (filename.group(1) or filename.group(2)):
            continue
        if BASE64_PART_HEADER.lower() in headers.lower():
            continue
        segments[index] = (
            b"\r\n" + headers + b"\r\n" + BASE64_PART_HEADER
            + b"\r\n\r\n" + base64.b64encode(content) + b"\r\n"
        )
        changed = True
    return delimiter.join(segments) if changed else body


def _s3_authorization(method: str, path: str) -> dict[str, str]:
    """SigV4 headers for a path-style GET/HEAD on the emulated bucket.

    The bucket policy only allows the CloudFront distribution, so an
    unsigned request is not a reliable way in even against the
    emulator; signing with the harness fake credentials mirrors how
    boto3 reaches the same bucket from inside the Lambda container.
    """
    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    host = f"{TARGET_CONNECT_HOST}:{TARGET_CONNECT_PORT}"
    canonical_headers = (
        f"host:{host}\n"
        "x-amz-content-sha256:UNSIGNED-PAYLOAD\n"
        f"x-amz-date:{amz_date}\n"
    )
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = "\n".join([
        method, urllib.parse.quote(path, safe="/~"), "",
        canonical_headers, signed_headers, "UNSIGNED-PAYLOAD",
    ])
    scope = f"{date_stamp}/us-east-1/s3/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256", amz_date, scope,
        hashlib.sha256(canonical_request.encode()).hexdigest(),
    ])
    def sign(key: bytes, message: str) -> bytes:
        return hmac.new(key, message.encode(), hashlib.sha256).digest()
    signing_key = sign(sign(sign(sign(b"AWS4test", date_stamp),
                                  "us-east-1"), "s3"), "aws4_request")
    signature = hmac.new(signing_key, string_to_sign.encode(),
                         hashlib.sha256).hexdigest()
    return {
        "Host": host,
        "X-Amz-Date": amz_date,
        "X-Amz-Content-Sha256": "UNSIGNED-PAYLOAD",
        "Authorization": (
            "AWS4-HMAC-SHA256 "
            f"Credential=test/{scope}, "
            f"SignedHeaders={signed_headers}, "
            f"Signature={signature}"
        ),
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
        if self._serve_bucket_object():
            return
        if not TARGET_HOST_HEADER:
            self.send_error(502, "FLOCI_FUNCTION_HOST is not configured")
            return
        body = self._read_body()
        content_type = self.headers.get("Content-Type") or ""
        if content_type.lower().startswith("multipart/form-data"):
            if len(body) > MAX_MULTIPART_BODY:
                self.send_error(
                    413,
                    "Multipart body too large for the emulated "
                    "Function URL (base64 transport limit)",
                )
                return
            body = encode_multipart_file_parts(body, content_type)
        emulated_origin = f"https://{TARGET_HOST_HEADER}"
        headers: dict[str, str] = {}
        for name, value in self.headers.items():
            lowered = name.lower()
            if lowered in HOP_BY_HOP or lowered in {"host", "content-length"}:
                continue
            if lowered == "accept-encoding" and STATIC_BUCKET:
                # HTML is rewritten below, so ask for identity
                # encoding instead of decoding gzip to patch URLs.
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

        payload = self._rewrite_asset_urls(response, payload)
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

    def _serve_bucket_object(self) -> bool:
        """Serve bucket prefixes from the emulated S3 bucket.

        Production serves /static/ and /media/, staging only
        /media/ (BUCKET_PREFIXES set by Compose). Returns True when
        the request was handled here instead of forwarded to the
        Function URL.
        """
        if not STATIC_BUCKET or self.command not in {"GET", "HEAD"}:
            return False
        parsed = urllib.parse.urlparse(self.path)
        if not parsed.path.startswith(BUCKET_PREFIXES):
            return False
        key_path = f"/{STATIC_BUCKET}{parsed.path}"
        headers = _s3_authorization(self.command, key_path)
        range_header = self.headers.get("Range")
        if range_header:
            headers["Range"] = range_header
        connection = http.client.HTTPConnection(
            TARGET_CONNECT_HOST, TARGET_CONNECT_PORT, timeout=60
        )
        try:
            connection.request(
                self.command, urllib.parse.quote(key_path, safe="/~"),
                headers=headers,
            )
            response = connection.getresponse()
            payload = response.read()
        except OSError as error:
            self.send_error(502, f"Emulated S3 unreachable: {error}")
            return True
        finally:
            connection.close()
        self.send_response(response.status, response.reason)
        for name, value in response.getheaders():
            lowered = name.lower()
            if lowered in HOP_BY_HOP or lowered in {
                "content-length", "x-amz-id-2", "x-amz-request-id",
            }:
                continue
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)
        return True

    def _rewrite_asset_urls(
        self, response: http.client.HTTPResponse, payload: bytes
    ) -> bytes:
        """Point emulated static/media URLs at this proxy.

        Production HTML carries emulated CloudFront URLs; staging
        media previews carry signed S3 URLs against the emulator
        endpoint host (floci:4566), which a browser cannot resolve.
        Both become loopback paths this proxy serves from the
        bucket; the signed query is stripped because the proxy
        signs its own bucket request.
        """
        if not STATIC_BUCKET:
            return payload
        content_type = (response.getheader("Content-Type") or "").lower()
        if "text/html" not in content_type:
            return payload
        text = payload.decode("utf-8", errors="replace")
        if CLOUDFRONT_HOST:
            for prefix in ("/static/", "/media/"):
                for scheme in ("https://", "http://", "//"):
                    text = text.replace(
                        f"{scheme}{CLOUDFRONT_HOST}{prefix}", prefix
                    )
        signed = re.compile(
            r"(?:https?:)?//"
            + re.escape(TARGET_CONNECT_HOST)
            + rf":{TARGET_CONNECT_PORT}/"
            + re.escape(STATIC_BUCKET)
            + r"(/(?:static|media)/[^\s\"'<>?)]+)"
            + r"(?:\?[^\s\"'<>)]*)?"
        )
        text = signed.sub(r"\1", text)
        return text.encode("utf-8")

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
