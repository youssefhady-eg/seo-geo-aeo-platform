"""Common contract every platform adapter implements."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from typing import Any


class NotSupported(Exception):
    """The adapter cannot perform this action (yet)."""


class PlatformError(Exception):
    """The platform returned something unusable. Messages must not contain secrets."""


class UncertainOutcome(PlatformError):
    """A write was (or may have been) sent and its result is unknown: timeout after sending,
    5xx, or an unreadable success body. The change may be live. Callers must NOT retry or
    revert automatically; flag the item for a human to check the site first."""


@dataclass(frozen=True)
class Capabilities:
    sync: bool = False
    snapshot: bool = False
    publish: bool = False
    undo: bool = False


@dataclass(frozen=True)
class ContentItem:
    external_id: str
    asset_type: str  # product | collection | page | blog_post
    language: str    # en | ar
    url: str
    slug: str
    title: str | None = None
    meta_title: str | None = None
    meta_description: str | None = None
    body_text: str = ""
    in_stock: bool = True
    featured_image_url: str | None = None
    featured_image_alt: str | None = None
    json_ld: Any = None
    paired_language_url: str | None = None

    def as_row(self) -> dict[str, Any]:
        return asdict(self)


class Adapter(ABC):
    platform: str
    capabilities = Capabilities()
    external_id_prefix: str

    @abstractmethod
    def sync(self) -> list[ContentItem]:
        """Returns the complete published catalogue, or raises. Never a partial list."""

    def snapshot(self, external_id: str) -> dict[str, Any]:
        raise NotSupported(f"{self.platform}: snapshot is not built yet")

    def publish(self, draft: dict[str, Any]) -> dict[str, Any]:
        raise NotSupported(f"{self.platform}: publish is not built yet")

    def undo(self, snapshot: dict[str, Any]) -> None:
        raise NotSupported(f"{self.platform}: undo is not built yet")
