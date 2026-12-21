"""Pydantic contract models for the bot endpoints and LLM action-plan output."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ALLOWED_N8N_WEBHOOK_PATHS = frozenset({
    "/webhook/provision-site",
    "/webhook/sync-site-brain",
    "/webhook/run-audit-report",
    "/webhook/research-calendar",
    "/webhook/onpage-optimize",
})

ALLOWED_WORKER_PATHS = frozenset({
    "/publish",
    "/undo",
    "/rollback",
    "/audit/openaeo",
    "/audit/cro-ux",
    "/discover-subdomains",
    "/site/health",
    "/llm/complete",
    "/credentials",
    "/sync",
    "/site/audit/latest",
    "/keywords/map-existing",
})

ALLOWED_ACTION_PATHS = ALLOWED_N8N_WEBHOOK_PATHS | ALLOWED_WORKER_PATHS


class TelegramUser(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: int
    username: str | None = None
    first_name: str | None = None
    language_code: str | None = None


class TelegramChat(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: int
    type: str = "private"


class TelegramMessage(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    message_id: int
    from_: TelegramUser | None = Field(default=None, alias="from")
    chat: TelegramChat
    date: int
    text: str | None = None
    caption: str | None = None


class TelegramCallbackQuery(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    from_: TelegramUser = Field(alias="from")
    message: TelegramMessage | None = None
    data: str | None = None


class BotHandleRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    update_id: int
    message: TelegramMessage | None = None
    callback_query: TelegramCallbackQuery | None = None
    received_at: datetime | None = None
    source: Literal["telegram", "shadow", "fixture"] = "telegram"


class InlineKeyboardButton(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    callback_data: str | None = None
    url: str | None = None


class InlineKeyboardMarkup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    inline_keyboard: list[list[InlineKeyboardButton]]


class ReplyChunk(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    parse_mode: Literal["HTML"] = "HTML"
    reply_markup: InlineKeyboardMarkup | None = None
    disable_web_page_preview: bool = True


class BotAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_id: str
    kind: Literal["n8n_webhook", "worker_http"]
    method: Literal["POST"] = "POST"
    path: str
    body: dict[str, Any] = Field(default_factory=dict)
    auth: Literal["webhook_header_auth", "worker_auth"]
    timeout_ms: int = Field(default=15000, gt=0)
    run_mode: Literal["background", "sync"] = "background"
    continuation_token: str | None = None
    max_tries: int = Field(default=1, ge=1)
    wait_for_completion: bool = False

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        path = str(value or "").strip()
        if (
            not path
            or not path.startswith("/")
            or path.startswith("//")
            or "://" in path
            or "\\" in path
            or "?" in path
            or "#" in path
            or any(ord(ch) < 32 for ch in path)
            or any(part == ".." for part in path.split("/"))
        ):
            raise ValueError("path must be an allowlisted relative path")
        if path not in ALLOWED_ACTION_PATHS:
            raise ValueError("path is not in the bot action allowlist")
        return path

    @model_validator(mode="after")
    def validate_kind_auth(self):
        if self.kind == "n8n_webhook":
            if self.path not in ALLOWED_N8N_WEBHOOK_PATHS or self.auth != "webhook_header_auth":
                raise ValueError("n8n_webhook actions require an allowlisted webhook path and webhook_header_auth")
        elif self.kind == "worker_http":
            if self.path not in ALLOWED_WORKER_PATHS or self.auth != "worker_auth":
                raise ValueError("worker_http actions require an allowlisted worker path and worker_auth")
        return self


class LlmStep(BaseModel):
    model_config = ConfigDict(extra="ignore")

    task: str = "tier2_fast"
    workflow: str = "wf09_bot"
    site_id: str | None = None
    messages: list[dict[str, Any]] = Field(default_factory=list)
    temperature: float = 0.2
    max_tokens: int = Field(default=1600, gt=0)
    json_mode: bool = True


class IntentClassification(BaseModel):
    model_config = ConfigDict(extra="ignore")

    intent: Literal[
        "chitchat_identity",
        "meta_about_last_reply",
        "site_qa",
        "site_qa_followup",
        "clarify_site",
        "command_help",
        "out_of_scope",
    ] = "site_qa"
    reply_language: Literal["ar", "en"] = "en"
    topics: list[Literal["prices", "issues", "plan", "telemetry", "cwv", "full"]] = Field(default_factory=list)
    explicit_entity: str | None = None
    uses_last_site: bool = False
    asks_multi_site: bool = False

    @field_validator("topics", mode="before")
    @classmethod
    def _clean_topics(cls, value):
        if value is None:
            return []
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, (list, tuple, set)):
            return []
        allowed = {"prices", "issues", "plan", "telemetry", "cwv", "full"}
        out: list[str] = []
        for item in value:
            key = str(item or "").strip().lower()
            if key in allowed and key not in out:
                out.append(key)
        return out

    @field_validator("reply_language", mode="before")
    @classmethod
    def _clean_language(cls, value):
        raw = str(value or "").strip().lower()
        return "ar" if raw.startswith("ar") else "en"


class BotResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str
    reply_chunks: list[ReplyChunk] = Field(default_factory=list)
    answer_callback: str | None = None
    actions: list[BotAction] = Field(default_factory=list)
    llm_step: LlmStep | None = None
    telemetry: dict[str, Any] = Field(default_factory=dict)


class BotActionError(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: str | None = None
    message: str
    retryable: bool = False


class BotActionResultRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    request_id: str
    action_id: str
    update_id: int
    continuation_token: str
    status: Literal["ok", "error", "timeout", "unsupported"]
    http_status: int | None = None
    response: Any | None = None
    error: BotActionError | None = None
    duration_ms: int | None = None


_FACT_LEAK_RE = re.compile(
    r"(?:الدليل|السبب\s+المحتمل|Evidence|Likely\s+cause)\s*[:：]?",
    re.I,
)
_SEVERITY_RE = re.compile(
    r"(?<![A-Za-z0-9])P[012](?![A-Za-z0-9])|[🔴🟠🟡🔵]|"
    r"(?:severity|priority)\s*[:：]",
    re.I,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MARKDOWN_RE = re.compile(
    r"\*\*|__|`|^\s*#{1,6}\s|^\s*[-*+]\s+|\[[^\]]+\]\([^)]+\)",
    re.M,
)
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
_PRICE_RE = re.compile(
    r"(?:[$€£¥₹]|"
    r"\b(?:USD|EUR|GBP|EGP|SAR|AED|QAR|KWD|BHD|OMR|JOD|ILS|TRY|CAD|AUD)\b|"
    r"جنيه|ج\.م|ريال|درهم|دينار|دولار|يورو|ليرة|شيكل)"
    r"\s*\d[\d,.\s]*|"
    r"\d[\d,.\s]*\s*(?:جنيه|ج\.م|ريال|درهم|دينار|دولار|يورو|ليرة|شيكل|"
    r"USD|EUR|GBP|EGP|SAR|AED|QAR|KWD|BHD|OMR|JOD|ILS|TRY|CAD|AUD|[$€£¥₹])|"
    r"\b(?:price|pricing|cost|costs?|fee|fees?|plan|package|سعر|أسعار|اسعار|باقة|باقات)\b"
    r"[^\n]{0,40}\d[\d,.]*",
    re.I,
)
_CURRENCY_TOKEN_RE = re.compile(
    r"[$€£¥₹]|\b(?:USD|EUR|GBP|EGP|SAR|AED|QAR|KWD|BHD|OMR|JOD|ILS|TRY|CAD|AUD)\b|"
    r"جنيه|ج\.م|ريال|درهم|دينار|دولار|يورو|ليرة|شيكل",
    re.I,
)


def _check_plan_text(text: str | None, *, pricing_available: bool) -> None:
    if not text:
        return
    value = str(text)
    if _FACT_LEAK_RE.search(value):
        raise ValueError("action plan text must not contain evidence/cause labels")
    if _SEVERITY_RE.search(value):
        raise ValueError("action plan text must not contain severity badges or P0/P1/P2 markers")
    if _HTML_TAG_RE.search(value):
        raise ValueError("action plan text must not contain HTML tags")
    if _MARKDOWN_RE.search(value):
        raise ValueError("action plan text must not contain markdown")
    if _URL_RE.search(value):
        raise ValueError("action plan text must not contain URLs")
    if _PRICE_RE.search(value) or _CURRENCY_TOKEN_RE.search(value):
        raise ValueError("action plan text must not contain prices")


class ActionBullet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    finding_id: str = Field(min_length=1, max_length=80)
    action: str = Field(min_length=1, max_length=280)
    pricing_available: bool = True

    @model_validator(mode="after")
    def validate_text(self):
        _check_plan_text(self.action, pricing_available=self.pricing_available)
        return self


class ActionPlanDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intro: str | None = Field(default=None, max_length=400)
    bullets: list[ActionBullet] = Field(default_factory=list, max_length=8)
    pricing_available: bool = True

    @model_validator(mode="after")
    def validate_plan(self):
        _check_plan_text(self.intro, pricing_available=self.pricing_available)
        for bullet in self.bullets:
            _check_plan_text(bullet.action, pricing_available=self.pricing_available)
        return self


__all__ = [
    "ALLOWED_ACTION_PATHS",
    "ALLOWED_N8N_WEBHOOK_PATHS",
    "ALLOWED_WORKER_PATHS",
    "ActionBullet",
    "ActionPlanDraft",
    "BotAction",
    "BotActionError",
    "BotActionResultRequest",
    "BotHandleRequest",
    "BotResponse",
    "InlineKeyboardButton",
    "InlineKeyboardMarkup",
    "IntentClassification",
    "LlmStep",
    "ReplyChunk",
    "TelegramCallbackQuery",
    "TelegramChat",
    "TelegramMessage",
    "TelegramUser",
]
