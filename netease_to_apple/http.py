"""Tiny HTTP layer built on the Python standard library only.

Design notes:
- HTTP error statuses are returned as normal responses; callers translate them
  into domain errors. This keeps Apple's error payloads available for messages.
- Responses are transparently gunzipped when needed. Apple sometimes returns a
  gzip body even when the request did not ask for one.
- Non-idempotent requests (POST) are never retried automatically, because a
  timeout after the server applied the write would otherwise create duplicates.
"""

from __future__ import annotations

import gzip
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Mapping

from .errors import NetworkError

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
_IDEMPOTENT_METHODS = {"GET", "HEAD", "OPTIONS"}


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        """Decode the body as UTF-8 JSON."""
        if not self.body:
            return None
        try:
            return json.loads(self.body.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"响应不是有效的 JSON：{exc}") from exc

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


def _decompress(body: bytes) -> bytes:
    if len(body) >= 2 and body[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(body)
        except OSError:
            return body
    return body


def _host(url: str) -> str:
    return urllib.parse.urlsplit(url).netloc or url


def request(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
    json_body: Any = None,
    form: Mapping[str, Any] | None = None,
    timeout: float = 30.0,
    retries: int = 2,
    backoff: float = 0.8,
) -> HttpResponse:
    """Perform an HTTP request and return status, headers and body.

    GET requests are retried on transient network errors and 502/503/504.
    POST requests are sent exactly once.
    """
    method = method.upper()
    hdrs: dict[str, str] = {"User-Agent": DEFAULT_USER_AGENT, "Accept-Encoding": "gzip"}
    if headers:
        hdrs.update({str(k): str(v) for k, v in headers.items() if v is not None})

    if params:
        query = urllib.parse.urlencode(
            [(k, v) for k, v in params.items() if v is not None], doseq=True
        )
        if query:
            url = f"{url}{'&' if '?' in url else '?'}{query}"

    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
    elif form is not None:
        data = urllib.parse.urlencode(
            [(k, v) for k, v in form.items() if v is not None]
        ).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded; charset=UTF-8")

    idempotent = method in _IDEMPOTENT_METHODS
    attempts = max(1, (retries + 1) if idempotent else 1)
    last_error: Exception | None = None

    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return HttpResponse(
                    status=resp.status,
                    headers={k.lower(): v for k, v in resp.headers.items()},
                    body=_decompress(raw),
                )
        except urllib.error.HTTPError as exc:
            raw = exc.read() if exc.fp is not None else b""
            response = HttpResponse(
                status=exc.code,
                headers={k.lower(): v for k, v in (exc.headers or {}).items()},
                body=_decompress(raw),
            )
            if idempotent and response.status in (502, 503, 504) and attempt + 1 < attempts:
                last_error = exc
                time.sleep(backoff * (2**attempt))
                continue
            return response
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError) as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(backoff * (2**attempt))
                continue
            break

    reason: Any = getattr(last_error, "reason", last_error)
    if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower():
        raise NetworkError(f"请求超时（{_host(url)}），请检查网络或代理后重试。")
    raise NetworkError(f"无法连接 {_host(url)}：{reason}。请检查网络或代理设置。")
