"""Resilient Telegram Bot API client with multi-IP failover.

Docker's DNS often returns only one Telegram API address, and an individual
Telegram edge IP can become temporarily unreachable. This client resolves DNS
plus optional fallback IPs and tries them in order while preserving TLS SNI and
certificate validation for api.telegram.org.
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import ssl
from typing import Any
from urllib.parse import urlencode

DEFAULT_FALLBACK_IPS = (
    "149.154.166.110",
    "149.154.167.220",
)


class TelegramAPIError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, retryable: bool = True) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class _IPHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, ip: str, *, timeout: float) -> None:
        super().__init__(host, 443, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip

    def connect(self) -> None:
        sock = socket.create_connection((self._ip, self.port), timeout=min(float(self.timeout or 4.0), 4.0))
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        # Long-poll getUpdates must be allowed to wait for the full read timeout.
        self.sock.settimeout(float(self.timeout or 15.0))


def _fallback_ips() -> list[str]:
    raw = os.environ.get("TELEGRAM_API_FALLBACK_IPS", "")
    if raw.strip():
        return [item.strip() for item in raw.split(",") if item.strip()]
    return list(DEFAULT_FALLBACK_IPS)


def candidate_ips() -> list[str]:
    ips: list[str] = []
    try:
        for info in socket.getaddrinfo("api.telegram.org", 443, socket.AF_INET, socket.SOCK_STREAM):
            ip = info[4][0]
            if isinstance(ip, str) and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    for ip in _fallback_ips():
        if ip not in ips:
            ips.append(ip)
    return ips


class TelegramAPI:
    def __init__(self, token: str, *, timeout: float = 15.0, connect_timeout: float = 4.0) -> None:
        self.token = str(token or "").strip()
        self.timeout = float(timeout)
        self.connect_timeout = float(connect_timeout)

    def call(self, method: str, payload: dict[str, Any] | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        if not self.token:
            raise TelegramAPIError("Telegram bot token is not configured", retryable=False)
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        read_timeout = float(timeout if timeout is not None else self.timeout)
        candidates = candidate_ips()
        if not candidates:
            raise TelegramAPIError("Could not resolve api.telegram.org")
        last_error = "no Telegram API IP reachable"
        for ip in candidates:
            conn: _IPHTTPSConnection | None = None
            try:
                conn = _IPHTTPSConnection("api.telegram.org", ip, timeout=read_timeout)
                conn.connect_timeout = self.connect_timeout
                conn.request(
                    "POST",
                    f"/bot{self.token}/{method}",
                    body=body,
                    headers={
                        "Content-Type": "application/json",
                        "Content-Length": str(len(body)),
                    },
                )
                resp = conn.getresponse()
                raw = resp.read()
                status = int(resp.status)
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                except (UnicodeDecodeError, json.JSONDecodeError):
                    data = {}
                if 200 <= status < 300 and isinstance(data, dict) and data.get("ok"):
                    return data
                description = str(data.get("description") or "")[:300] if isinstance(data, dict) else ""
                if status in (429, 500, 502, 503, 504):
                    last_error = f"{ip}: HTTP {status} {description}".strip()
                    continue
                raise TelegramAPIError(
                    f"{ip}: HTTP {status} {description}".strip(),
                    status=status,
                    retryable=status != 400 and status != 401 and status != 403,
                )
            except TelegramAPIError:
                raise
            except (OSError, ssl.SSLError, http.client.HTTPException, TimeoutError) as exc:
                last_error = f"{ip}: {type(exc).__name__}"
                continue
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
            continue
        raise TelegramAPIError(f"All Telegram API IPs failed: {last_error}")

    def delete_webhook(self) -> dict[str, Any]:
        return self.call("deleteWebhook", {"drop_pending_updates": False})

    def get_updates(self, offset: int, *, poll_timeout: int = 30) -> list[dict[str, Any]]:
        data = self.call(
            "getUpdates",
            {"offset": int(offset), "timeout": int(poll_timeout), "allowed_updates": ["message", "callback_query"]},
            timeout=poll_timeout + 10,
        )
        result = data.get("result")
        return [item for item in result if isinstance(item, dict)] if isinstance(result, list) else []

    def send_message(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.call("sendMessage", payload, timeout=20)

    def answer_callback_query(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.call("answerCallbackQuery", payload, timeout=15)
