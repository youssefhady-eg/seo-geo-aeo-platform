"""Telegram long-polling relay and shared relay retry helpers.

Telegram delivers updates through getUpdates (no public webhook/domain needed).
Each update is forwarded to the local n8n WF09 webhook with its configured
header credential; n8n keeps all existing bot/worker/action logic unchanged.

The classification/backoff/poison-dead-letter helpers are shared with
telegram_gateway.py so neither relay path can tight-loop or silently drop a
poison update.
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
DEFAULT_MAX_POISON_ATTEMPTS = 3
BACKOFF_SEQUENCE = (2.0, 4.0, 8.0, 16.0, 30.0, 60.0)
MAX_DEAD_LETTERS = 100

OUTCOME_OK = "ok"
OUTCOME_POISON = "poison_retryable"
OUTCOME_HOLD_CONFIG = "hold_config"
OUTCOME_HOLD_TRANSIENT = "hold_transient"

POISON_STATUSES = frozenset({400, 413, 415, 422})
CONFIG_STATUSES = frozenset({401, 403, 404})
TRANSIENT_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


def classify_forward_result(status_code: int | None = None, error_name: str | None = None) -> str:
    """Classify n8n forward outcome. Unknown/transport errors hold transiently."""
    if status_code is not None:
        try:
            code = int(status_code)
        except (TypeError, ValueError):
            code = None
        if code is not None:
            if 200 <= code < 300:
                return OUTCOME_OK
            if code in POISON_STATUSES:
                return OUTCOME_POISON
            if code in CONFIG_STATUSES:
                return OUTCOME_HOLD_CONFIG
            if code in TRANSIENT_STATUSES:
                return OUTCOME_HOLD_TRANSIENT
    return OUTCOME_HOLD_TRANSIENT


def backoff_delay(failure_number: int) -> float:
    """Return capped exponential delay: 2, 4, 8, 16, 30, 60, 60, ... seconds."""
    try:
        n = int(failure_number)
    except (TypeError, ValueError):
        n = 1
    n = max(1, n)
    return float(BACKOFF_SEQUENCE[min(n - 1, len(BACKOFF_SEQUENCE) - 1)])


class RelayTracker:
    """Small pure state tracker shared by gateway and legacy poller."""

    def __init__(self, max_poison_attempts: int = DEFAULT_MAX_POISON_ATTEMPTS) -> None:
        self.max_poison_attempts = max(1, int(max_poison_attempts or DEFAULT_MAX_POISON_ATTEMPTS))
        self.consecutive_forward_failures = 0
        self.last_forward_ok = False
        self.last_forward_error: str | None = None
        self.updates_dead_lettered = 0
        self.dead_letters: list[dict[str, Any]] = []
        self._poison_attempts: dict[int, int] = {}

    def record_forward_ok(self) -> None:
        self.consecutive_forward_failures = 0
        self.last_forward_ok = True
        self.last_forward_error = None

    def record_forward_failure(
        self, outcome: str, status_code: int | None = None, error_name: str | None = None,
    ) -> float:
        self.consecutive_forward_failures += 1
        self.last_forward_ok = False
        if status_code is not None:
            try:
                self.last_forward_error = f"HTTP {int(status_code)}"
            except (TypeError, ValueError):
                self.last_forward_error = "HTTP error"
        elif error_name:
            self.last_forward_error = str(error_name)[:80]
        else:
            self.last_forward_error = str(outcome or "forward failed")[:80]
        return backoff_delay(self.consecutive_forward_failures)

    def record_poison_attempt(
        self, update_id: int, status_code: int | None = None, reason: str = OUTCOME_POISON,
    ) -> tuple[bool, int]:
        uid = int(update_id)
        attempts = self._poison_attempts.get(uid, 0) + 1
        self._poison_attempts[uid] = attempts
        if attempts >= self.max_poison_attempts:
            self._poison_attempts.pop(uid, None)
            self.record_dead_letter(uid, status_code, attempts, reason)
            return True, attempts
        return False, attempts

    def record_dead_letter(
        self, update_id: int, status_code: int | None, attempts: int, reason: str,
    ) -> dict[str, Any]:
        entry = {
            "update_id": int(update_id),
            "status_code": int(status_code) if status_code is not None else None,
            "attempts": int(attempts),
            "reason": str(reason or OUTCOME_POISON)[:80],
        }
        self.dead_letters.append(entry)
        if len(self.dead_letters) > MAX_DEAD_LETTERS:
            self.dead_letters = self.dead_letters[-MAX_DEAD_LETTERS:]
        self.updates_dead_lettered += 1
        return entry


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
        max_poison_attempts: int = DEFAULT_MAX_POISON_ATTEMPTS,
    ) -> None:
        self.token = str(token or "").strip()
        self.forward_url = str(forward_url or "").strip()
        self.header_name = str(header_name or "").strip()
        self.header_value = str(header_value or "").strip()
        self.poll_timeout = max(1, int(poll_timeout))
        self.forward_timeout = max(1, int(forward_timeout))
        self.client = client or httpx.Client()
        self._owns_client = client is None
        self.tracker = RelayTracker(max_poison_attempts=max_poison_attempts)
        self.next_backoff = 0.0
        self._fetch_failures = 0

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

    def _note_fetch_failure(self) -> float:
        self._fetch_failures += 1
        self.next_backoff = backoff_delay(self._fetch_failures)
        return self.next_backoff

    def fetch_updates(self, offset: int) -> list[dict[str, Any]]:
        try:
            resp = self.client.post(
                self._api_url("getUpdates"),
                json={
                    "offset": int(offset),
                    "timeout": self.poll_timeout,
                    "allowed_updates": ["message", "callback_query"],
                },
                timeout=self.poll_timeout + 15,
            )
        except Exception:
            self._note_fetch_failure()
            raise
        status = int(resp.status_code)
        if status == 409:
            # A webhook is still registered; remove it and back off before retrying.
            self.delete_webhook()
            delay = self._note_fetch_failure()
            log.warning("Telegram getUpdates conflict 409; webhook removed; backing off %.1fs", delay)
            return []
        if status >= 400:
            self._note_fetch_failure()
            resp.raise_for_status()
        self._fetch_failures = 0
        self.next_backoff = 0.0
        data = resp.json()
        if not isinstance(data, dict) or not data.get("ok"):
            log.warning("Telegram getUpdates returned ok=false")
            return []
        result = data.get("result")
        return [item for item in result if isinstance(item, dict)] if isinstance(result, list) else []

    def forward_update(self, update: dict[str, Any]) -> tuple[str, int | None, str | None]:
        headers = {self.header_name: self.header_value} if self.header_name and self.header_value else {}
        try:
            resp = self.client.post(
                self.forward_url,
                headers=headers,
                json=update,
                timeout=self.forward_timeout,
            )
            status = int(resp.status_code)
            outcome = classify_forward_result(status)
            if outcome == OUTCOME_OK:
                return outcome, status, None
            log.warning(
                "n8n webhook forward failed with HTTP %s for update %s (outcome=%s)",
                status, update.get("update_id"), outcome,
            )
            return outcome, status, f"HTTP {status}"
        except Exception as exc:  # pragma: no cover - network failure path
            name = type(exc).__name__
            log.warning("n8n webhook forward failed for update %s: %s", update.get("update_id"), name)
            return classify_forward_result(None, name), None, name

    def run_once(self, offset: int) -> int:
        """Fetch one batch; advance only on accepted/dead-lettered updates."""
        self.next_backoff = 0.0
        updates = self.fetch_updates(offset)
        for update in updates:
            update_id = update.get("update_id")
            if not isinstance(update_id, int) or update_id < offset:
                continue
            outcome, status_code, error_name = self.forward_update(update)
            if outcome == OUTCOME_OK:
                self.tracker.record_forward_ok()
                offset = update_id + 1
                continue
            self.tracker.record_forward_failure(outcome, status_code, error_name)
            if outcome == OUTCOME_POISON:
                dead, attempts = self.tracker.record_poison_attempt(update_id, status_code, outcome)
                if dead:
                    offset = update_id + 1
                    continue
                self.next_backoff = backoff_delay(attempts)
                return offset
            self.next_backoff = backoff_delay(self.tracker.consecutive_forward_failures)
            return offset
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
        max_poison_attempts=int(os.environ.get("TELEGRAM_MAX_POISON_ATTEMPTS", DEFAULT_MAX_POISON_ATTEMPTS)),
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
            delay = 0.0
            try:
                offset = poller.run_once(offset)
                delay = float(poller.next_backoff or 0.0)
            except Exception as exc:
                log.warning("Telegram poll cycle failed: %s", type(exc).__name__)
                delay = float(poller.next_backoff or backoff_delay(1))
            if delay > 0 and not stop["requested"]:
                time.sleep(delay)
    finally:
        poller.close()
        log.info("Telegram polling relay stopped")
    return 0


__all__ = [
    "BACKOFF_SEQUENCE",
    "DEFAULT_MAX_POISON_ATTEMPTS",
    "OUTCOME_HOLD_CONFIG",
    "OUTCOME_HOLD_TRANSIENT",
    "OUTCOME_OK",
    "OUTCOME_POISON",
    "RelayTracker",
    "TelegramPoller",
    "backoff_delay",
    "classify_forward_result",
]


if __name__ == "__main__":
    raise SystemExit(main())
