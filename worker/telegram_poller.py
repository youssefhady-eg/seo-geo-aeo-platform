"""Telegram long-polling relay for the bot.

Telegram delivers updates through getUpdates (no public webhook/domain needed).
Each update is forwarded to the local n8n WF09 webhook with its configured
header credential; n8n keeps all existing bot/worker/action logic unchanged.
"""
from __future__ import annotations

import logging
import os
import signal
import time
from typing import Any

import httpx

log = logging.getLogger("worker.telegram_poller")

DEFAULT_POLL_TIMEOUT = 30
DEFAULT_FORWARD_TIMEOUT = 15
DEFAULT_BACKOFF_SECONDS = 3.0


class TelegramPoller:
    def __init__(
        self,
        *,
        token: str,
        forward_url: str,
        header_name: str,
        header_value: str,
        client: httpx.Client | None = None,
        poll_timeout: int = DEFAULT_POLL_TIMEOUT,
        forward_timeout: int = DEFAULT_FORWARD_TIMEOUT,
    ) -> None:
        self.token = str(token or "").strip()
        self.forward_url = str(forward_url or "").strip()
        self.header_name = str(header_name or "").strip()
        self.header_value = str(header_value or "").strip()
        self.poll_timeout = max(1, int(poll_timeout))
        self.forward_timeout = max(1, int(forward_timeout))
        self.client = client or httpx.Client()
        self._owns_client = client is None

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _api_url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.token}/{method}"

    def delete_webhook(self) -> bool:
        try:
            resp = self.client.post(
                self._api_url("deleteWebhook"),
                json={"drop_pending_updates": False},
                timeout=self.forward_timeout,
            )
            ok = 200 <= resp.status_code < 300
            if not ok:
                log.warning("Telegram deleteWebhook failed with HTTP %s", resp.status_code)
            return ok
        except Exception as exc:  # pragma: no cover - network failure path
            log.warning("Telegram deleteWebhook failed: %s", type(exc).__name__)
            return False

    def fetch_updates(self, offset: int) -> list[dict[str, Any]]:
        resp = self.client.post(
            self._api_url("getUpdates"),
            json={
                "offset": int(offset),
                "timeout": self.poll_timeout,
                "allowed_updates": ["message", "callback_query"],
            },
            timeout=self.poll_timeout + 15,
        )
        if resp.status_code == 409:
            # A webhook is still registered; remove it and retry on the next cycle.
            self.delete_webhook()
            return []
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or not data.get("ok"):
            log.warning("Telegram getUpdates returned ok=false")
            return []
        result = data.get("result")
        return [item for item in result if isinstance(item, dict)] if isinstance(result, list) else []

    def forward_update(self, update: dict[str, Any]) -> bool:
        headers = {self.header_name: self.header_value} if self.header_name and self.header_value else {}
        try:
            resp = self.client.post(
                self.forward_url,
                headers=headers,
                json=update,
                timeout=self.forward_timeout,
            )
            if 200 <= resp.status_code < 300:
                return True
            log.warning("n8n webhook forward failed with HTTP %s for update %s", resp.status_code, update.get("update_id"))
            return False
        except Exception as exc:  # pragma: no cover - network failure path
            log.warning("n8n webhook forward failed for update %s: %s", update.get("update_id"), type(exc).__name__)
            return False

    def run_once(self, offset: int) -> int:
        """Fetch one batch and advance the offset only after n8n accepts each update."""
        updates = self.fetch_updates(offset)
        for update in updates:
            update_id = update.get("update_id")
            if not isinstance(update_id, int) or update_id < offset:
                continue
            if not self.forward_update(update):
                return offset
            offset = update_id + 1
        return offset


def main() -> int:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Never log Telegram Bot API URLs: they contain the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    forward_url = os.environ.get("TELEGRAM_UPDATE_FORWARD_URL", "").strip()
    header_name = os.environ.get("N8N_WEBHOOK_HEADER_NAME", "").strip()
    header_value = os.environ.get("N8N_WEBHOOK_HEADER_VALUE", "").strip()
    if not token or not forward_url or not header_name or not header_value:
        log.error("Telegram poller configuration is incomplete")
        return 2

    poller = TelegramPoller(
        token=token,
        forward_url=forward_url,
        header_name=header_name,
        header_value=header_value,
        poll_timeout=int(os.environ.get("TELEGRAM_POLL_TIMEOUT", DEFAULT_POLL_TIMEOUT)),
    )
    stop = {"requested": False}

    def _stop(signum, frame):  # noqa: ANN001
        stop["requested"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    log.info("Telegram polling relay starting")
    try:
        poller.delete_webhook()
        offset = 0
        while not stop["requested"]:
            try:
                offset = poller.run_once(offset)
            except Exception as exc:
                log.warning("Telegram poll cycle failed: %s", type(exc).__name__)
                time.sleep(DEFAULT_BACKOFF_SECONDS)
    finally:
        poller.close()
        log.info("Telegram polling relay stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
