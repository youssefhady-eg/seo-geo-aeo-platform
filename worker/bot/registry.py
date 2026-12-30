"""Single typed catalog for all bot commands, help and uniform usage blocks."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from worker.bot.telegram_fmt import code_chip, escape_html, format_usage


@dataclass(frozen=True)
class CommandSpec:
    name: str
    description: str
    example: str
    required_args: tuple[str, ...] = ()
    optional_args: tuple[str, ...] = ()
    pending_single_domain: bool = False

    @property
    def usage_args(self) -> str:
        parts = [f"<{arg}>" for arg in self.required_args]
        parts.extend(f"[{arg}]" for arg in self.optional_args)
        return " ".join(parts)

    @property
    def usage_line(self) -> str:
        args = self.usage_args
        return f"/{self.name}" + (f" {args}" if args else "")

    @property
    def help_line(self) -> str:
        return self.usage_line

    def usage_html(self) -> str:
        return format_usage(self.usage_line, self.description, self.example)


COMMAND_ORDER: tuple[str, ...] = (
    "help", "sites", "addsite", "editsite", "cancel", "discover", "cro",
    "health", "report", "audit", "queue", "pending", "approve", "reject",
    "draft", "optimize", "sync", "research", "status", "undo",
    "memory", "remember", "forget",
)

_SPECS: tuple[CommandSpec, ...] = (
    CommandSpec("help", "Show the full command reference.", "/help"),
    CommandSpec("sites", "List active sites permitted for your account.", "/sites"),
    CommandSpec("addsite", "Guided wizard to add and provision a new site.", "/addsite"),
    CommandSpec(
        "editsite", "Guided update for an existing site, including optional aliases.",
        "/editsite example.com", required_args=("domain",),
    ),
    CommandSpec("cancel", "Cancel the current guided flow or pending prompt.", "/cancel"),
    CommandSpec(
        "discover", "Discover and fingerprint live subdomains for a domain.",
        "/discover example.com", required_args=("domain",), pending_single_domain=True,
    ),
    CommandSpec(
        "cro", "Run a UI/UX, design, CTA and CRO audit.",
        "/cro example.com /pricing", required_args=("domain",), optional_args=("target",),
        pending_single_domain=True,
    ),
    CommandSpec(
        "health", "Get unified SEO/GEO/CWV health and measured blockers.",
        "/health example.com", required_args=("domain",), pending_single_domain=True,
    ),
    CommandSpec(
        "report", "Run the full SEO/GEO/AEO report and CWV refresh.",
        "/report example.com", required_args=("domain",), pending_single_domain=True,
    ),
    CommandSpec(
        "audit", "Run a live OpenAEO readiness audit.",
        "/audit example.com", required_args=("domain",), pending_single_domain=True,
    ),
    CommandSpec("queue", "Show content-calendar queue counts and pending work.", "/queue"),
    CommandSpec("pending", "List drafts waiting for approval.", "/pending", optional_args=("domain",)),
    CommandSpec(
        "approve", "Approve and publish a pending draft at the version you reviewed.",
        "/approve 00000000-0000-0000-0000-000000000000 v2",
        required_args=("calendar_id", "version"),
    ),
    CommandSpec(
        "reject", "Reject a pending draft.",
        "/reject 00000000-0000-0000-0000-000000000000", required_args=("calendar_id",),
    ),
    CommandSpec(
        "draft", "Draft a new content post for a site.",
        "/draft example.com sample-topic", required_args=("domain",), optional_args=("keyword",),
    ),
    CommandSpec(
        "optimize", "Optimize an existing page using context-aware instructions.",
        "/optimize example.com /pricing improve the hero CTA",
        required_args=("domain",), optional_args=("target", "instructions"),
    ),
    CommandSpec(
        "sync", "Sync Site Brain pages for a domain.",
        "/sync example.com", required_args=("domain",), pending_single_domain=True,
    ),
    CommandSpec(
        "research", "Run keyword research and update the content calendar.",
        "/research example.com shipping", required_args=("domain",), optional_args=("topic",),
    ),
    CommandSpec("status", "Show worker, sync, queue and LLM budget status.", "/status"),
    CommandSpec(
        "undo", "Roll back a published post by snapshot or site.",
        "/undo example.com", required_args=("snapshot_id | domain",), optional_args=("slug",),
    ),
    CommandSpec("memory", "Show or clear saved memories.", "/memory [clear]", optional_args=("action",)),
    CommandSpec(
        "remember", "Save a user or site memory.",
        "/remember <key>: <value>  |  /remember <domain> <key>: <value>",
        optional_args=("domain_or_key", "value"),
    ),
    CommandSpec(
        "forget", "Delete a saved memory.",
        "/forget <key>  |  /forget <domain> <key>",
        optional_args=("domain_or_key", "key"),
    ),
)

COMMANDS: dict[str, CommandSpec] = {spec.name: spec for spec in _SPECS}
REGISTRY = COMMANDS


def command_names() -> tuple[str, ...]:
    return COMMAND_ORDER


def all_commands() -> tuple[CommandSpec, ...]:
    return tuple(COMMANDS[name] for name in COMMAND_ORDER)


def get_command(name: str) -> CommandSpec | None:
    return COMMANDS.get(str(name or "").strip().lstrip("/").lower())


def usage_html(name: str) -> str:
    spec = get_command(name)
    if spec is None:
        raise KeyError(name)
    return spec.usage_html()


def help_html() -> str:
    lines = ["<b>Command Reference</b>", ""]
    for spec in all_commands():
        lines.append(f"• {code_chip(spec.usage_line)} — {escape_html(spec.description)}")
    return "\n".join(lines)


_CAPABILITY_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Sites & Onboarding", ("help", "sites", "addsite", "editsite", "cancel")),
    ("Audits & Health", ("discover", "cro", "health", "report", "audit")),
    ("Sync & Research", ("sync", "research")),
    ("Drafting & Publishing", ("queue", "pending", "draft", "optimize", "approve", "reject")),
    ("Undo & Status", ("undo", "status")),
    ("Memory", ("memory", "remember", "forget")),
)
_CONVERSATIONAL_CAPABILITIES: tuple[dict[str, str], ...] = (
    {
        "key": "site_qa",
        "description_en": "Natural-language site Q&A from measured site data (prices, issues, action plan, CWV, telemetry).",
        "description_ar": "أسئلة طبيعية عن مواقعك من البيانات المقاسة (الأسعار، المشاكل، خطة العمل، CWV، القياس).",
    },
    {
        "key": "general_seo_qa",
        "description_en": "General SEO/GEO/AEO Q&A and educational guidance (best practices, CWV thresholds, schema, llms.txt).",
        "description_ar": "أسئلة عامة عن SEO/GEO/AEO وإرشادات تعليمية (أفضل الممارسات، عتبات CWV، schema، llms.txt).",
    },
)
_AR_GROUP_TITLES = {
    "Sites & Onboarding": "المواقع والإعداد",
    "Audits & Health": "التدقيق والصحة",
    "Sync & Research": "المزامنة والبحث",
    "Drafting & Publishing": "الصياغة والنشر",
    "Undo & Status": "التراجع والحالة",
    "Memory": "الذاكرة",
}


def capability_catalog() -> list[dict]:
    """Grouped capability catalog sourced only from the 23-command registry."""
    groups: list[dict] = []
    seen: set[str] = set()
    for title, names in _CAPABILITY_GROUPS:
        commands: list[dict[str, str]] = []
        for name in names:
            spec = COMMANDS.get(name)
            if spec is None or name in seen:
                continue
            seen.add(name)
            commands.append({
                "name": spec.name,
                "usage": spec.usage_line,
                "description": spec.description,
                "example": spec.example,
            })
        groups.append({"group": title, "commands": commands})
    # Guard: never silently omit a registered command from the catalog.
    remaining = [{"name": COMMANDS[n].name, "usage": COMMANDS[n].usage_line, "description": COMMANDS[n].description, "example": COMMANDS[n].example}
                 for n in COMMAND_ORDER if n in COMMANDS and n not in seen]
    if remaining:
        groups.append({"group": "Other Commands", "commands": remaining})
    groups.append({
        "group": "Conversational Q&A",
        "commands": [],
        "capabilities": [dict(item) for item in _CONVERSATIONAL_CAPABILITIES],
    })
    return groups


def capability_summary(lang: Literal["ar", "en"] = "en") -> str:
    """Telegram-safe concise capability summary generated directly from capability_catalog()."""
    ar = str(lang or "en").lower().startswith("ar")
    lines = ["<b>قدرات المساعد</b>" if ar else "<b>Assistant Capabilities</b>"]
    for group in capability_catalog():
        commands = group.get("commands") or []
        if commands:
            title = _AR_GROUP_TITLES.get(group["group"], group["group"]) if ar else group["group"]
            chips = " ".join(code_chip(item["usage"]) for item in commands)
            lines.append(f"• <b>{escape_html(title)}</b>: {chips}")
        for cap in group.get("capabilities") or []:
            desc = cap.get("description_ar") if ar else cap.get("description_en")
            if desc:
                lines.append(f"• {escape_html(desc)}")
    lines.append(
        "أرسل <code>/help</code> للتفاصيل." if ar
        else "Send <code>/help</code> for details."
    )
    return "\n".join(lines)


__all__ = [
    "COMMANDS",
    "COMMAND_ORDER",
    "REGISTRY",
    "CommandSpec",
    "all_commands",
    "capability_catalog",
    "capability_summary",
    "command_names",
    "get_command",
    "help_html",
    "usage_html",
]
