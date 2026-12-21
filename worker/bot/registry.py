"""Single typed catalog for all bot commands, help and uniform usage blocks."""
from __future__ import annotations

from dataclasses import dataclass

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
        "approve", "Approve and publish a pending draft.",
        "/approve 00000000-0000-0000-0000-000000000000",
        required_args=("calendar_id",), optional_args=("version",),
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


__all__ = [
    "COMMANDS",
    "COMMAND_ORDER",
    "REGISTRY",
    "CommandSpec",
    "all_commands",
    "command_names",
    "get_command",
    "help_html",
    "usage_html",
]
