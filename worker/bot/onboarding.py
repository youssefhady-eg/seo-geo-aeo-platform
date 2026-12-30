"""Onboarding state machine for /addsite, /editsite, subdomains and credential validation."""
from __future__ import annotations

import json
import re
import uuid
from typing import Any

from adapters.registry import ADAPTERS
from worker.bot import repo, state
from worker.bot.composer import render_chunks
from worker.bot.models import BotAction, BotResponse, InlineKeyboardButton, InlineKeyboardMarkup, ReplyChunk
from worker.bot.sanitize import clean_aliases, normalize_domain, strip_invisible
from worker.bot.telegram_fmt import code_chip, escape_html

VALID_ADAPTERS = tuple(sorted(ADAPTERS.keys()))
DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
_CRED_META_KEYS = {"has_cms_write", "has_gsc_read", "has_ga4_read"}


_VIEWER_DENY = "⛔ Read-only viewer accounts cannot run this action."
_OTHER_OWNER_DENY = "⛔ Another user has an active onboarding flow in this chat."
_EXISTING_SITE_DENY = (
    "⛔ This domain is already registered. Re-provisioning it requires a tenant owner/admin "
    "or approval access (can_approve) on the existing site."
)
_EDIT_SITE_DENY = (
    "⛔ Editing site aliases requires a tenant owner/admin "
    "or approval access (can_approve) on this site."
)


def _existing_site_authorized(conn, user: dict, domain: str) -> tuple[dict | None, bool]:
    """Return (existing active site for domain, requester may re-provision it)."""
    dom = normalize_domain(domain)
    if not dom:
        return None, False
    site = repo.get_site_by_domain(dom, tenant_id=None, conn=conn)
    if not site:
        return None, False
    same_tenant = str(site.get("tenant_id") or "") == str(user.get("tenant_id") or "")
    if not same_tenant:
        return site, False
    return site, repo.can_reprovision_site(str(user.get("user_id") or ""), str(site.get("site_id") or ""), conn=conn)


def _reply(
    request_id: str,
    text: str,
    *,
    markup=None,
    actions=None,
    answer_callback=None,
    telemetry: dict[str, Any] | None = None,
) -> BotResponse:
    chunks = render_chunks(text)
    out = []
    for idx, chunk in enumerate(chunks):
        out.append(ReplyChunk(text=chunk, reply_markup=markup if idx == len(chunks) - 1 else None))
    return BotResponse(
        request_id=request_id,
        reply_chunks=out,
        actions=actions or [],
        answer_callback=answer_callback,
        telemetry=(telemetry if telemetry is not None else {"onboarding": True}),
    )


def _flow_owned_by_other(state_row: dict | None, telegram_user_id: int) -> bool:
    if not isinstance(state_row, dict):
        return False
    if str(state_row.get("mode") or "") not in ("add", "edit"):
        return False
    owner_tg = int((state_row.get("payload") or {}).get("telegram_user_id") or 0)
    return owner_tg != 0 and owner_tg != int(telegram_user_id)


def _platform_markup() -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(text=name, callback_data=f"onb_plat:{name}") for name in VALID_ADAPTERS]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _is_redacted_placeholder(value) -> bool:
    return isinstance(value, str) and strip_invisible(value).strip().lower() == "[redacted]"


def _contains_redacted(value) -> bool:
    if isinstance(value, str):
        return _is_redacted_placeholder(value)
    if isinstance(value, dict):
        return any(_contains_redacted(k) or _contains_redacted(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_contains_redacted(v) for v in value)
    return False


def _clean_creds(value):
    if isinstance(value, list):
        return [_clean_creds(v) for v in value]
    if isinstance(value, dict):
        return {strip_invisible(str(k)): _clean_creds(v) for k, v in value.items()}
    if isinstance(value, str):
        cleaned = strip_invisible(value)
        return "" if _is_redacted_placeholder(cleaned) else cleaned
    return value


def _usable_creds(creds) -> bool:
    if not isinstance(creds, dict) or isinstance(creds, list):
        return False
    return any(
        k not in _CRED_META_KEYS and str(v if v is not None else "").strip() != ""
        for k, v in creds.items()
    )


def analyze_creds(platform: str, raw: str) -> dict[str, Any]:
    """Strict JSON validation for JSON-like input; platform shorthand for plain text; skip/blank."""
    plat = str(platform or "custom").lower()
    value = strip_invisible(raw or "").strip()
    if not value or value.lower() == "skip":
        return {"kind": "skip"}
    if value[0] in '{["':
        try:
            parsed = json.loads(value)
        except Exception:
            return {"kind": "invalid"}
        if _contains_redacted(parsed):
            return {"kind": "invalid"}
        parsed = _clean_creds(parsed)
        if not _usable_creds(parsed):
            return {"kind": "invalid"}
        return {"kind": "ok", "creds": parsed}
    if plat == "wordpress" and ":" in value:
        user, _, password = value.partition(":")
        creds = {"app_user": user.strip(), "app_password": password.strip(), "has_cms_write": True}
    elif plat == "shopify":
        toks = value.split()
        creds = {"admin_access_token": toks[0], **({"blog_id": toks[1]} if len(toks) > 1 else {}), "has_cms_write": True}
    elif plat == "salla":
        creds = {"oauth_token": value, "has_cms_write": True}
    elif plat == "zid" and ":" in value:
        manager, _, access = value.partition(":")
        creds = {"manager_token": manager.strip(), "access_token": access.strip(), "has_cms_write": True}
    else:
        creds = {"access_token": value, "has_cms_write": True}
    if _contains_redacted(creds):
        return {"kind": "invalid"}
    creds = _clean_creds(creds)
    if not _usable_creds(creds):
        return {"kind": "invalid"}
    return {"kind": "ok", "creds": creds}


def _cred_hint(platform: str) -> str:
    return (
        f"Send credentials for <b>{escape_html(platform)}</b> as a JSON object "
        "(for example <code>{\"access_token\":\"***\"}</code>) or send <code>skip</code> "
        "to use custom public crawl without credentials."
    )


def _cred_example(platform: str) -> str:
    return '{"access_token":"***"}'


def _platform_text(text: str) -> str:
    return strip_invisible(text or "").strip().lower()


def start_addsite(conn, user: dict, chat_id: int, telegram_user_id: int, request_id: str) -> BotResponse:
    if repo.is_viewer(user):
        return _reply(request_id, _VIEWER_DENY, telemetry={"viewer_blocked": True})
    existing = repo.get_onboarding_state(chat_id, conn=conn)
    if _flow_owned_by_other(existing, telegram_user_id):
        return _reply(request_id, _OTHER_OWNER_DENY)
    payload = {
        "tenant_id": user.get("tenant_id"),
        "user_id": user.get("user_id"),
        "telegram_approval_chat_id": chat_id,
        "telegram_user_id": telegram_user_id,
    }
    repo.upsert_onboarding_state(chat_id, "add", "domain", payload, conn=conn)
    return _reply(
        request_id,
        "🧭 <b>Add New Site (Step 1/7)</b>\n"
        "Send the site domain (e.g. <code>example.com</code>).\n"
        "Send <code>/cancel</code> anytime to abort.",
    )


def start_editsite(conn, user: dict, chat_id: int, telegram_user_id: int, domain: str, request_id: str) -> BotResponse:
    if repo.is_viewer(user):
        return _reply(request_id, _VIEWER_DENY, telemetry={"viewer_blocked": True})
    existing = repo.get_onboarding_state(chat_id, conn=conn)
    if _flow_owned_by_other(existing, telegram_user_id):
        return _reply(request_id, _OTHER_OWNER_DENY)
    dom = normalize_domain(domain)
    if not dom or not DOMAIN_RE.match(dom):
        return _reply(request_id, "⚠️ Send a valid bare domain, e.g. <code>/editsite example.com</code>.")
    site = repo.get_site_by_domain(dom, tenant_id=str(user.get("tenant_id")), conn=conn)
    if site is None and bool(user.get("is_platform_admin")):
        site = repo.get_site_by_domain(dom, tenant_id=None, conn=conn)
    if site is None or not repo.can_reprovision_site(
        str(user.get("user_id") or ""), str(site.get("site_id") or ""), conn=conn
    ):
        return _reply(request_id, _EDIT_SITE_DENY)
    payload = {
        "tenant_id": user.get("tenant_id"),
        "user_id": user.get("user_id"),
        "telegram_approval_chat_id": chat_id,
        "telegram_user_id": telegram_user_id,
        "domain": site["domain"],
        "site_id": site["site_id"],
    }
    repo.upsert_onboarding_state(chat_id, "edit", "edit_aliases", payload, conn=conn)
    return _reply(
        request_id,
        f"✏️ <b>Edit Site: {code_chip(site['domain'])}</b>\n"
        "Send updated aliases (comma/newline separated) or <code>skip</code> to leave unchanged.\n"
        "Send <code>/cancel</code> anytime to abort.",
    )


def cancel(conn, chat_id: int, telegram_user_id: int, request_id: str, user: dict | None = None) -> BotResponse:
    if user is not None and repo.is_viewer(user):
        return _reply(request_id, _VIEWER_DENY, telemetry={"viewer_blocked": True})
    existing = repo.get_onboarding_state(chat_id, conn=conn)
    if _flow_owned_by_other(existing, telegram_user_id):
        return _reply(request_id, _OTHER_OWNER_DENY)
    repo.delete_onboarding_state(chat_id, conn=conn)
    state.clear_session_mode(conn, chat_id, telegram_user_id)
    return _reply(request_id, "❌ Action cancelled.")


def _provision_action(payload: dict[str, Any], platform: str, creds: dict | None, chat_id: int, user: dict, request_id: str) -> BotAction:
    action_id = uuid.uuid4().hex
    domain = str(payload.get("domain") or "")
    body: dict[str, Any] = {
        "tenant_id": str(user.get("tenant_id")),
        "domain": domain,
        "platform_adapter": platform,
        "niche": payload.get("niche") or "",
        "telegram_approval_chat_id": chat_id,
        "requester_user_id": str(user.get("user_id") or ""),
        "monthly_post_quota": int(payload.get("monthly_post_quota") or 10),
        "monthly_token_cap": int(payload.get("monthly_token_cap") or 2500000),
        "en_enabled": payload.get("en_enabled", True) is not False,
        "ar_enabled": payload.get("ar_enabled", True) is not False,
        "ar_dialect": payload.get("ar_dialect") or "msa",
    }
    if payload.get("parent_domain"):
        body["parent_domain"] = payload["parent_domain"]
    if creds:
        body["credentials"] = creds
    token = state.sign_continuation({
        "kind": "provision_site",
        "action_id": action_id,
        "request_id": request_id,
        "tenant_id": str(user.get("tenant_id")),
        "user_id": str(user.get("user_id")),
        "chat_id": chat_id,
        "telegram_user_id": payload.get("telegram_user_id"),
        "domain": domain,
        "aliases": list(payload.get("aliases") or []),
        "platform_adapter": platform,
        "site_existed": bool(payload.get("site_existed")),
        "existing_site_id": str(payload.get("existing_site_id") or ""),
    })
    return BotAction(
        action_id=action_id,
        kind="n8n_webhook",
        path="/webhook/provision-site",
        auth="webhook_header_auth",
        run_mode="background",
        timeout_ms=60000,
        body=body,
        continuation_token=token,
    )


def _complete_add(
    conn,
    user: dict,
    chat_id: int,
    payload: dict[str, Any],
    platform: str,
    creds: dict | None,
    request_id: str,
    *,
    telemetry: dict[str, Any] | None = None,
) -> BotResponse:
    dom = str(payload.get("domain") or "")
    existing_site, authorized = _existing_site_authorized(conn, user, dom)
    if existing_site and not authorized:
        repo.delete_onboarding_state(chat_id, conn=conn)
        return _reply(request_id, _EXISTING_SITE_DENY, telemetry=telemetry)
    payload = dict(payload)
    if existing_site:
        payload["site_existed"] = True
        payload["existing_site_id"] = str(existing_site.get("site_id") or "")
    else:
        payload["site_existed"] = False
        payload.pop("existing_site_id", None)
    action = _provision_action(payload, platform, creds, chat_id, user, request_id)
    repo.delete_onboarding_state(chat_id, conn=conn)
    note = "with encrypted credentials" if creds else "public crawl without credentials"
    return _reply(
        request_id,
        f"⏳ Provisioning {code_chip(dom)} ({escape_html(platform)}, {note})…",
        actions=[action],
        telemetry=telemetry,
    )


def handle_text(conn, user: dict, chat_id: int, telegram_user_id: int, state_row: dict, text: str, request_id: str) -> BotResponse:
    if repo.is_viewer(user):
        return _reply(request_id, _VIEWER_DENY, telemetry={"viewer_blocked": True})
    if _flow_owned_by_other(state_row, telegram_user_id):
        return _reply(request_id, _OTHER_OWNER_DENY)
    mode = str(state_row.get("mode") or "add")
    step = str(state_row.get("step") or "")
    payload = dict(state_row.get("payload") or {})
    payload.update({
        "tenant_id": user.get("tenant_id"),
        "user_id": user.get("user_id"),
        "telegram_approval_chat_id": chat_id,
        "telegram_user_id": telegram_user_id,
    })
    value = strip_invisible(text or "").strip()

    if mode == "edit" or step in ("edit_aliases", "aliases_edit"):
        if not value or value.lower() in ("skip", "-"):
            repo.delete_onboarding_state(chat_id, conn=conn)
            return _reply(request_id, "No changes made; aliases left unchanged.")
        aliases = clean_aliases(value)
        if not aliases:
            return _reply(request_id, "⚠️ Send at least one valid alias (or <code>skip</code>).")
        site_id = payload.get("site_id")
        if not site_id:
            site = repo.get_site_by_domain(payload.get("domain", ""), tenant_id=None, conn=conn)
            site_id = site.get("site_id") if site else None
        if not site_id or not repo.can_reprovision_site(
            str(user.get("user_id") or ""), str(site_id), conn=conn
        ):
            repo.delete_onboarding_state(chat_id, conn=conn)
            return _reply(request_id, _EDIT_SITE_DENY)
        repo.update_site_aliases(str(site_id), aliases, conn=conn)
        repo.delete_onboarding_state(chat_id, conn=conn)
        return _reply(
            request_id,
            f"✅ Updated aliases for {code_chip(payload.get('domain') or '')}: "
            + ", ".join(code_chip(a) for a in aliases[:20]),
        )

    if step == "domain":
        dom = normalize_domain(value)
        if not dom or not DOMAIN_RE.match(dom):
            return _reply(request_id, "⚠️ Please send a valid bare domain (e.g. <code>example.com</code>), or <code>/cancel</code>.")
        existing_site, authorized = _existing_site_authorized(conn, user, dom)
        if existing_site and not authorized:
            return _reply(request_id, _EXISTING_SITE_DENY)
        payload["domain"] = dom
        if existing_site:
            payload["site_existed"] = True
            payload["existing_site_id"] = str(existing_site.get("site_id") or "")
        else:
            payload["site_existed"] = False
            payload.pop("existing_site_id", None)
        repo.upsert_onboarding_state(chat_id, mode, "niche", payload, conn=conn)
        return _reply(request_id, f"✅ Domain: {code_chip(dom)}\n\n<b>Step 2/7 — Niche &amp; Seed Keywords</b>\nDescribe the site's niche and core seed keywords.")
    if step == "subdomains_select":
        return _reply(request_id, "⚠️ Please click <b>Continue</b> or <b>Skip Subdomains</b> above (or send <code>/cancel</code>).")
    if step == "niche":
        payload["niche"] = value[:500]
        repo.upsert_onboarding_state(chat_id, mode, "languages", payload, conn=conn)
        return _reply(request_id, "<b>Step 3/7 — Languages</b>\nReply with one of: <code>EN</code>, <code>AR</code>, or <code>EN + AR</code>.")
    if step == "languages":
        low = value.lower()
        en = "en" in low or "both" in low or "english" in low or "انجليز" in low or "إنجليز" in low
        ar = "ar" in low or "both" in low or "arabic" in low or "عرب" in low
        if not en and not ar:
            return _reply(request_id, "⚠️ Please reply <code>EN</code>, <code>AR</code>, or <code>EN + AR</code>.")
        payload["en_enabled"], payload["ar_enabled"] = en, ar
        if ar:
            repo.upsert_onboarding_state(chat_id, mode, "ar_dialect", payload, conn=conn)
            return _reply(request_id, "<b>Step 3b — Arabic Commercial Dialect</b>\nReply with one of: <code>MSA</code>, <code>Egyptian</code>, or <code>Gulf</code>.")
        payload["ar_dialect"] = "msa"
        repo.upsert_onboarding_state(chat_id, mode, "quota", payload, conn=conn)
        return _reply(request_id, "<b>Step 4/7 — Monthly Post Quota &amp; Token Cap</b>\nSend <code>&lt;posts&gt; &lt;tokens&gt;</code> (e.g. <code>20 2500000</code>) or <code>default</code>.")
    if step == "ar_dialect":
        low = value.lower()
        dialect = "egyptian" if low.startswith("egy") or "مصر" in low else (
            "gulf" if low.startswith(("gul", "kha")) or "خليج" in low else (
                "msa" if low == "msa" or "فصحى" in low or "standard" in low else ""
            )
        )
        if not dialect:
            return _reply(request_id, "⚠️ Please reply <code>MSA</code>, <code>Egyptian</code>, or <code>Gulf</code>.")
        payload["ar_dialect"] = dialect
        repo.upsert_onboarding_state(chat_id, mode, "quota", payload, conn=conn)
        return _reply(request_id, f"✅ Arabic dialect set to <b>{escape_html(dialect)}</b>.\n\n<b>Step 4/7 — Monthly Post Quota &amp; Token Cap</b>\nSend <code>&lt;posts&gt; &lt;tokens&gt;</code> or <code>default</code>.")
    if step == "quota":
        low = value.lower()
        nums = re.findall(r"\d+", value)
        if low != "default" and not nums:
            return _reply(request_id, "⚠️ Please send <code>&lt;posts&gt; &lt;tokens&gt;</code> or <code>default</code>.")
        payload["monthly_post_quota"] = 10 if low == "default" else (int(nums[0]) or 10)
        payload["monthly_token_cap"] = 2500000 if low == "default" else int(nums[1]) if len(nums) > 1 else 2500000
        if payload.get("platform_adapter"):
            repo.upsert_onboarding_state(chat_id, mode, "aliases", payload, conn=conn)
            return _reply(request_id, "✅ Quota saved.\n\n<b>Step 6/7 — Aliases (optional)</b>\nSend comma/newline-separated aliases or <code>skip</code>.")
        repo.upsert_onboarding_state(chat_id, mode, "platform", payload, conn=conn)
        return _reply(
            request_id,
            "✅ Quota saved.\n\n<b>Step 5/7 — Platform / CMS Adapter</b>\nChoose the platform below or reply with the adapter name.",
            markup=_platform_markup(),
        )
    if step == "platform":
        plat = _platform_text(value)
        if plat not in VALID_ADAPTERS:
            return _reply(request_id, "⚠️ Please choose a registered platform adapter or use the buttons.", markup=_platform_markup())
        payload["platform_adapter"] = plat
        repo.upsert_onboarding_state(chat_id, mode, "aliases", payload, conn=conn)
        return _reply(request_id, "<b>Step 6/7 — Aliases (optional)</b>\nSend comma/newline-separated aliases (Arabic/English/Franco) or <code>skip</code>.")
    if step == "aliases":
        if not value or value.lower() in ("skip", "-"):
            payload["aliases"] = []
        else:
            aliases = clean_aliases(value)
            if not aliases:
                return _reply(request_id, "⚠️ Send comma/newline-separated aliases or <code>skip</code>.")
            payload["aliases"] = aliases
        plat = str(payload.get("platform_adapter") or "custom")
        if plat == "custom":
            return _complete_add(conn, user, chat_id, payload, "custom", None, request_id)
        repo.upsert_onboarding_state(chat_id, mode, "credentials", payload, conn=conn)
        return _reply(request_id, f"<b>Step 7/7 — Credentials</b>\n{_cred_hint(plat)}")
    if step in ("credentials", "sub_credentials", "sub_confirm_custom"):
        plat = str(payload.get("platform_adapter") or "custom")
        if step in ("sub_credentials", "sub_confirm_custom"):
            cur = payload.get("current_sub") or {}
            plat = str(cur.get("detected_adapter") or "custom")
        info = {"kind": "skip"} if step == "sub_confirm_custom" else analyze_creds(plat, value)
        if info["kind"] == "invalid":
            repo.upsert_onboarding_state(chat_id, mode, "credentials", payload, conn=conn)
            return _reply(
                request_id,
                "⚠️ <b>Invalid credentials format.</b>\n"
                f"Send a JSON object with your <b>{escape_html(plat)}</b> credentials, e.g. "
                f"<code>{escape_html(_cred_example(plat))}</code>.\nOr type <code>skip</code> to use public crawl (no credentials).",
                telemetry={"onboarding": True, "sensitive": True},
            )
        creds = info.get("creds") if info["kind"] == "ok" else None
        effective = plat if creds else "custom"
        if step in ("sub_credentials", "sub_confirm_custom"):
            cur = payload.get("current_sub") or {}
            payload = dict(payload)
            payload["domain"] = cur.get("domain") or payload.get("domain")
        return _complete_add(
            conn, user, chat_id, payload, effective, creds, request_id,
            telemetry={"onboarding": True, "sensitive": True},
        )
    if step == "provisioning":
        return _reply(request_id, "⏳ Provisioning is already in progress. Please wait for the result.")
    repo.delete_onboarding_state(chat_id, conn=conn)
    return _reply(request_id, "Onboarding state was reset. Send <code>/addsite</code> to start again.")


def handle_callback(
    conn,
    user: dict,
    chat_id: int,
    telegram_user_id: int,
    state_row: dict | None,
    action: str,
    parts: list[str],
    request_id: str,
) -> BotResponse:
    if repo.is_viewer(user):
        return _reply(request_id, _VIEWER_DENY, telemetry={"viewer_blocked": True})
    action = str(action or "")
    if action == "confirm_addsite":
        return start_addsite(conn, user, chat_id, telegram_user_id, request_id)
    if action == "confirm_editsite":
        return start_editsite(conn, user, chat_id, telegram_user_id, parts[1] if len(parts) > 1 else "", request_id)
    if action == "confirm_cancel":
        return cancel(conn, chat_id, telegram_user_id, request_id, user=user)
    if action == "onb_plat":
        if _flow_owned_by_other(state_row, telegram_user_id):
            return _reply(request_id, _OTHER_OWNER_DENY)
        if not state_row or state_row.get("step") != "platform":
            return _reply(request_id, "No active platform selection.")
        payload = dict(state_row.get("payload") or {})
        payload.update({"tenant_id": user.get("tenant_id"), "user_id": user.get("user_id"),
                        "telegram_approval_chat_id": chat_id, "telegram_user_id": telegram_user_id})
        plat = _platform_text(parts[1] if len(parts) > 1 else "")
        if plat not in VALID_ADAPTERS:
            return _reply(request_id, "⚠️ Unknown platform adapter.", markup=_platform_markup())
        payload["platform_adapter"] = plat
        repo.upsert_onboarding_state(chat_id, state_row.get("mode") or "add", "aliases", payload, conn=conn)
        return _reply(request_id, "<b>Step 6/7 — Aliases (optional)</b>\nSend comma/newline-separated aliases or <code>skip</code>.")
    if action == "add_sub":
        existing = repo.get_onboarding_state(chat_id, conn=conn)
        if _flow_owned_by_other(existing, telegram_user_id):
            return _reply(request_id, _OTHER_OWNER_DENY)
        sub = normalize_domain(parts[1] if len(parts) > 1 else "")
        adapter = (parts[2] if len(parts) > 2 else "custom").lower()
        root = normalize_domain(parts[3] if len(parts) > 3 else "")
        if not sub or not DOMAIN_RE.match(sub):
            return _reply(request_id, "⚠️ Invalid subdomain.")
        if adapter not in VALID_ADAPTERS:
            adapter = "custom"
        payload = {
            "tenant_id": user.get("tenant_id"), "user_id": user.get("user_id"),
            "telegram_approval_chat_id": chat_id, "telegram_user_id": telegram_user_id,
            "domain": sub, "parent_domain": root or "", "platform_adapter": adapter,
        }
        repo.upsert_onboarding_state(chat_id, "add", "niche", payload, conn=conn)
        return _reply(
            request_id,
            f"🌐 <b>Add Subdomain: {code_chip(sub)}</b> ({escape_html(adapter)}, parent: {code_chip(root or '')})\n"
            "Describe the subdomain niche and core seed keywords.",
        )
    if action == "sub_toggle":
        return _reply(
            request_id,
            "ℹ️ Legacy <code>sub_toggle</code> callback is a no-op; use <code>sub_continue</code> or <code>sub_skip</code>.",
        )
    if action in ("sub_continue", "sub_skip"):
        if _flow_owned_by_other(state_row, telegram_user_id):
            return _reply(request_id, _OTHER_OWNER_DENY)
        if not state_row or state_row.get("step") != "subdomains_select":
            return _reply(request_id, "No active subdomain selection.")
        payload = dict(state_row.get("payload") or {})
        payload.update({"tenant_id": user.get("tenant_id"), "user_id": user.get("user_id"),
                        "telegram_approval_chat_id": chat_id, "telegram_user_id": telegram_user_id})
        payload["selected_subdomains"] = []
        payload["pending_subdomains"] = []
        repo.upsert_onboarding_state(chat_id, state_row.get("mode") or "add", "niche", payload, conn=conn)
        return _reply(request_id, f"✅ Root domain: {code_chip(payload.get('domain') or '')}\n\n<b>Step 2/7 — Niche &amp; Seed Keywords</b>\nDescribe the site's niche and core seed keywords.")
    return _reply(request_id, "Unknown onboarding action.")


__all__ = [
    "DOMAIN_RE",
    "VALID_ADAPTERS",
    "analyze_creds",
    "cancel",
    "handle_callback",
    "handle_text",
    "start_addsite",
    "start_editsite",
]
