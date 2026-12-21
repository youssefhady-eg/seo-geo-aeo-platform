"""Pure RBAC-safe site resolver (domains, aliases, last-site context, picker fallback)."""
from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, field_validator

from worker.bot.sanitize import clean_aliases, normalize_alias_text, normalize_domain, strip_invisible

_DOMAIN_RE = re.compile(
    r"(?i)(?<![@\w.-])(?:https?://)?(?:www\.)?"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}(?![a-z0-9-])"
)
_MULTI_SITE_RE = re.compile(
    r"\b(?:compare|comparison|versus|vs|all\s+sites|every\s+site|multiple\s+sites)\b|"
    r"قارن|مقارنة|كل\s+المواقع|جميع\s+المواقع|المواقع\s+كلها|أي\s+مواقع|اي\s+مواقع",
    re.I,
)


class PermittedSite(BaseModel):
    model_config = ConfigDict(extra="ignore")

    site_id: str
    domain: str
    aliases: list[str] = []

    @field_validator("site_id", mode="before")
    @classmethod
    def _site_id_str(cls, value):
        return str(value or "").strip()

    @field_validator("domain", mode="before")
    @classmethod
    def _domain_norm(cls, value):
        return normalize_domain(str(value or ""))

    @field_validator("aliases", mode="before")
    @classmethod
    def _aliases(cls, value):
        if value is None:
            return []
        return clean_aliases(value)


class SiteResolution(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["resolved", "multi_site", "unpermitted_domain", "ambiguous", "needs_picker"]
    site_id: str | None = None
    domain: str | None = None
    candidates: list[PermittedSite] = []
    matched_domains: list[str] = []
    reason: str = ""


def _coerce_sites(permitted_sites) -> list[PermittedSite]:
    out: list[PermittedSite] = []
    for item in permitted_sites or []:
        if isinstance(item, PermittedSite):
            out.append(item)
        elif isinstance(item, dict):
            out.append(PermittedSite.model_validate(item))
        elif hasattr(item, "model_dump"):
            out.append(PermittedSite.model_validate(item.model_dump()))
        else:
            out.append(PermittedSite(
                site_id=getattr(item, "site_id", ""),
                domain=getattr(item, "domain", ""),
                aliases=getattr(item, "aliases", []),
            ))
    return out


def _extract_domains(raw_text: str) -> list[str]:
    text = strip_invisible(raw_text or "")
    seen: set[str] = set()
    domains: list[str] = []
    for match in _DOMAIN_RE.finditer(text):
        domain = normalize_domain(match.group(0).rstrip(".,;:!?؟،)»\"'"))
        if not domain or "." not in domain or domain in seen:
            continue
        seen.add(domain)
        domains.append(domain)
    return domains


def _resolved(site: PermittedSite, reason: str) -> SiteResolution:
    return SiteResolution(
        kind="resolved", site_id=site.site_id, domain=site.domain, reason=reason,
    )


def resolve_site(
    permitted_sites,
    raw_text: str,
    last_site_id: str | None = None,
    *,
    multi_site: bool = False,
) -> SiteResolution:
    """Resolve the target site using RBAC-permitted sites only.

    Priority: explicit permitted domains (>1 => multi_site), explicit unpermitted
    domain (never fallback), longest unique alias/domain-stem, ambiguous alias tie,
    multi-site/list intent, fresh last_site_id, otherwise needs_picker. Never falls
    back to the largest site or generic token overlap.
    """
    sites = _coerce_sites(permitted_sites)
    if not sites:
        return SiteResolution(kind="needs_picker", candidates=[], reason="no_permitted_sites")

    by_domain = {site.domain: site for site in sites if site.domain}
    explicit_domains = _extract_domains(raw_text)
    explicit_permitted: list[PermittedSite] = []
    explicit_unpermitted: list[str] = []
    seen_permitted: set[str] = set()
    for domain in explicit_domains:
        site = by_domain.get(domain)
        if site is not None:
            if site.site_id not in seen_permitted:
                seen_permitted.add(site.site_id)
                explicit_permitted.append(site)
        else:
            explicit_unpermitted.append(domain)

    if len(explicit_permitted) >= 2:
        return SiteResolution(
            kind="multi_site",
            candidates=explicit_permitted,
            matched_domains=[site.domain or "" for site in explicit_permitted],
            reason="multiple_explicit_domains",
        )
    if explicit_unpermitted:
        return SiteResolution(
            kind="unpermitted_domain",
            matched_domains=explicit_unpermitted,
            reason="explicit_domain_not_permitted",
        )
    if len(explicit_permitted) == 1:
        return _resolved(explicit_permitted[0], "explicit_domain")

    padded_text = " " + normalize_alias_text(raw_text) + " "
    matches: list[tuple[int, PermittedSite]] = []
    for site in sites:
        stem = (site.domain or "").split(".")[0]
        candidate_keys = [site.domain or "", stem, *site.aliases]
        best_len = 0
        for candidate in candidate_keys:
            key = normalize_alias_text(candidate)
            if len(key) < 2:
                continue
            if f" {key} " in padded_text and len(key) > best_len:
                best_len = len(key)
        if best_len:
            matches.append((best_len, site))

    if matches:
        longest = max(length for length, _ in matches)
        tied = [site for length, site in matches if length == longest]
        unique: list[PermittedSite] = []
        seen_ids: set[str] = set()
        for site in tied:
            if site.site_id not in seen_ids:
                seen_ids.add(site.site_id)
                unique.append(site)
        if len(unique) > 1:
            return SiteResolution(
                kind="ambiguous", candidates=unique, reason="ambiguous_alias",
            )
        return _resolved(unique[0], "alias")

    if multi_site or _MULTI_SITE_RE.search(normalize_alias_text(raw_text)):
        return SiteResolution(
            kind="multi_site", candidates=sites, reason="multi_site_intent",
        )

    if last_site_id:
        last_id = str(last_site_id)
        for site in sites:
            if site.site_id == last_id:
                return _resolved(site, "last_site")
        return SiteResolution(
            kind="needs_picker", candidates=sites, reason="last_site_not_permitted",
        )

    return SiteResolution(kind="needs_picker", candidates=sites, reason="no_site_signal")


resolve = resolve_site

__all__ = [
    "PermittedSite",
    "SiteResolution",
    "resolve",
    "resolve_site",
]
