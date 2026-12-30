"""All 23 bot commands, RBAC checks, in-process worker calls and action dispatch."""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from worker import correlate
from worker.bot import composer, onboarding, registry, repo, state, site_resolver
from worker.bot.models import (
    BotAction,
    BotResponse,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyChunk,
)
from worker.bot.sanitize import normalize_domain, strip_invisible
from worker.bot.telegram_fmt import code_chip, escape_html

UUID_RE = __import__("re").compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", __import__("re").I)
# Batch 11.1: viewer is strictly read-only (/cancel mutates onboarding/session state).
VIEWER_ALLOWED_COMMANDS = frozenset({"help", "sites", "health", "status", "queue", "pending", "memory"})
VIEWER_DENY_HTML = "⛔ Read-only viewer accounts cannot run this action."


@dataclass
class CommandContext:
    conn: Any
    user: dict[str, Any]
    permitted_sites: list[dict[str, Any]]
    chat_id: int
    telegram_user_id: int
    source: str
    request_id: str
    update_id: int


def make_response(
    request_id: str,
    text: str | None = None,
    *,
    markup: InlineKeyboardMarkup | None = None,
    actions: list[BotAction] | None = None,
    answer_callback: str | None = None,
    chunks: list[str] | None = None,
    telemetry: dict[str, Any] | None = None,
) -> BotResponse:
    texts = chunks if chunks is not None else composer.render_chunks(text or "")
    if not texts:
        texts = [""]
    reply_chunks = [
        ReplyChunk(text=chunk, reply_markup=markup if idx == len(texts) - 1 else None)
        for idx, chunk in enumerate(texts)
    ]
    return BotResponse(
        request_id=request_id,
        reply_chunks=reply_chunks,
        actions=actions or [],
        answer_callback=answer_callback,
        telemetry=(telemetry or {}),
    )


def empty_response(request_id: str) -> BotResponse:
    return BotResponse(request_id=request_id)


def _site_by_id(permitted: list[dict[str, Any]], site_id: str) -> dict[str, Any] | None:
    for site in permitted:
        if str(site.get("site_id")) == str(site_id):
            return site
    return None


def picker_markup(sites) -> InlineKeyboardMarkup | None:
    buttons = []
    for site in sites:
        if isinstance(site, dict):
            sid = str(site.get("site_id") or "")
            dom = str(site.get("domain") or "")
        else:
            sid = str(getattr(site, "site_id", "") or "")
            dom = str(getattr(site, "domain", "") or "")
        if not sid or not dom:
            continue
        buttons.append(InlineKeyboardButton(text=dom, callback_data=composer.truncate_utf8(f"site_pick:{sid}", 64)))
    if not buttons:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[b] for b in buttons])


def picker_response(ctx: CommandContext, sites, text: str, *, pending: dict | None = None) -> BotResponse:
    if pending is not None:
        state.set_session_mode(
            ctx.conn, ctx.chat_id, ctx.telegram_user_id, "site_picker", "picker",
            {"telegram_user_id": ctx.telegram_user_id, **pending},
        )
    return make_response(ctx.request_id, text, markup=picker_markup(sites))


def _usage(ctx: CommandContext, cmd: str, note: str | None = None) -> BotResponse:
    html = registry.usage_html(cmd)
    if note:
        html += "\n\n" + note
    return make_response(ctx.request_id, html)


def _set_await(ctx: CommandContext, cmd: str) -> None:
    state.set_session_mode(
        ctx.conn, ctx.chat_id, ctx.telegram_user_id, "await_arg", cmd,
        {"telegram_user_id": ctx.telegram_user_id, "command": cmd},
    )


def _touch(ctx: CommandContext, site: dict[str, Any]) -> None:
    state.record_site_context(
        ctx.conn, ctx.chat_id, ctx.telegram_user_id,
        site["site_id"], str(site.get("domain") or ""), "command",
    )


def _resolve_domain(ctx: CommandContext, cmd: str, args: str, raw_domain: str) -> tuple[dict[str, Any] | None, BotResponse | None]:
    dom = normalize_domain(raw_domain)
    if not dom:
        return None, _usage(ctx, cmd)
    res = site_resolver.resolve_site(ctx.permitted_sites, raw_domain, last_site_id=None)
    if res.kind == "resolved" and res.site_id:
        site = _site_by_id(ctx.permitted_sites, res.site_id)
        if site:
            return site, None
    candidates = res.candidates if res.kind == "ambiguous" and res.candidates else [
        site_resolver.PermittedSite(**{k: site.get(k) for k in ("site_id", "domain", "aliases") if site.get(k) is not None})
        for site in ctx.permitted_sites
    ]
    if not ctx.permitted_sites:
        return None, make_response(ctx.request_id, "⛔ No permitted active sites for your account.")
    pending = {"command": cmd, "args": args, "candidates": [c.site_id for c in candidates]}
    return None, picker_response(
        ctx, candidates,
        f"🔎 I couldn't match {code_chip(raw_domain)} to a permitted site. Choose a site:",
        pending=pending,
    )


def _cmd_help(ctx: CommandContext, args: str) -> BotResponse:
    return make_response(ctx.request_id, registry.help_html())


def _cmd_sites(ctx: CommandContext, args: str) -> BotResponse:
    rows = repo.get_sites_overview(ctx.user, conn=ctx.conn)
    if not rows:
        return make_response(ctx.request_id, "No active sites are permitted for your account.")
    lines = [f"<b>Active Sites ({len(rows)})</b>"]
    for s in rows:
        lines.append(
            f"• {code_chip(s['domain'])} — {escape_html(s.get('platform_adapter') or 'custom')} · "
            f"credentials: {escape_html(s.get('credential_status') or 'public crawl')} · "
            f"pages: {int(s.get('pages_count') or 0)} · blog posts: {int(s.get('blog_post_count') or 0)} · "
            f"plan P0/P1/P2: {int(s.get('p0_count') or 0)}/{int(s.get('p1_count') or 0)}/{int(s.get('p2_count') or 0)} · "
            f"GSC ready: {'yes' if s.get('gsc_ready') else 'no'} · "
            f"GA4 ready: {'yes' if s.get('ga4_ready') else 'no'} · "
            f"Bing ready: {'yes' if s.get('bing_ready') else 'no'}"
        )
    return make_response(ctx.request_id, "\n".join(lines))


def _cmd_queue(ctx: CommandContext, args: str) -> BotResponse:
    domain = args.split()[0] if args.split() else None
    rows = repo.get_queue(ctx.user, domain, conn=ctx.conn)
    if not rows:
        return make_response(ctx.request_id, "No queued or pending items.")
    lines = [f"<b>Content Queue ({len(rows)})</b>"]
    for r in rows:
        lines.append(
            f"• {code_chip(r['domain'])} · {escape_html(r.get('status'))} · "
            f"{escape_html(r.get('target_keyword') or '')} · v{int(r.get('draft_version') or 0)}"
        )
    return make_response(ctx.request_id, "\n".join(lines))


def _cmd_pending(ctx: CommandContext, args: str) -> BotResponse:
    domain = args.split()[0] if args.split() else None
    rows = repo.get_pending_drafts(ctx.user, domain, conn=ctx.conn)
    if not rows:
        return make_response(ctx.request_id, "No drafts awaiting approval.")
    reply_chunks: list[ReplyChunk] = []
    for r in rows:
        cid = str(r["calendar_id"])
        ver = int(r.get("draft_version") or 1)
        text = (
            f"<b>Pending Approval</b>\n"
            f"Site: {code_chip(r['domain'])}\n"
            f"Calendar: {code_chip(cid)}\n"
            f"Keyword: {escape_html(r.get('target_keyword') or '')}\n"
            f"Title: {escape_html((r.get('draft_title') or '')[:120])}\n"
            f"Language: {escape_html(r.get('language') or '')} · version v{ver}"
        )
        markup = None
        if r.get("can_approve") or ctx.user.get("role") in ("owner", "admin"):
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Approve", callback_data=composer.truncate_utf8(f"approve:{cid}:v{ver}", 64)),
                InlineKeyboardButton(text="Reject", callback_data=composer.truncate_utf8(f"reject:{cid}:v{ver}", 64)),
            ]])
        pieces = composer.render_chunks(text)
        for idx, piece in enumerate(pieces):
            reply_chunks.append(ReplyChunk(text=piece, reply_markup=markup if idx == len(pieces) - 1 else None))
    return BotResponse(request_id=ctx.request_id, reply_chunks=reply_chunks)


def _cmd_draft(ctx: CommandContext, args: str) -> BotResponse:
    parts = args.split()
    if len(parts) < 2:
        return _usage(ctx, "draft")
    site, err = _resolve_domain(ctx, "draft", args, parts[0])
    if err:
        return err
    keyword = " ".join(parts[1:]).strip()
    row = repo.insert_draft(ctx.user, site["domain"], keyword, conn=ctx.conn)
    if not row:
        return make_response(ctx.request_id, "⛔ Not authorized to queue drafts for that site.")
    _touch(ctx, site)
    return make_response(
        ctx.request_id,
        f"✅ Draft queued for {code_chip(site['domain'])}: <b>{escape_html(row.get('target_keyword') or keyword)}</b> "
        f"(<code>{escape_html(row.get('status') or 'queued')}</code>).",
    )


def _clean_error_detail(detail: Any) -> str:
    if isinstance(detail, dict):
        detail = detail.get("detail") or detail.get("message") or detail
    return escape_html(str(detail)[:240])


def _publish_in_process(ctx: CommandContext, calendar_id: str, version: int) -> BotResponse:
    from fastapi import HTTPException
    from worker.app import PublishRequest, publish

    try:
        result = publish(PublishRequest(calendar_id=UUID(calendar_id), telegram_user_id=int(ctx.telegram_user_id), draft_version=int(version)))
    except HTTPException as exc:
        return make_response(ctx.request_id, f"⛔ Publish failed: {_clean_error_detail(exc.detail)}")
    except Exception:
        return make_response(ctx.request_id, "⛔ Publish failed safely; please try again later.")
    status = result.get("status")
    url = result.get("published_url") or ""
    delivery = result.get("delivery_mode") or "live"
    lines = [
        f"<b>Publish result</b>: <b>{escape_html(status or 'unknown')}</b> ({escape_html(delivery)})",
        f"Calendar: {code_chip(result.get('calendar_id') or calendar_id)}",
    ]
    if url:
        lines.append(f"URL: {code_chip(url)}")
    if delivery == "copy_ready":
        pkg = result.get("copy_ready_summary") or {}
        lines.append(f"Copy-ready package: {escape_html(pkg.get('title') or '')} ({int(pkg.get('html_chars') or 0)} chars)")
    markup = None
    if result.get("snapshot_id"):
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Undo", callback_data=composer.truncate_utf8(f"undo:{result['snapshot_id']}", 64))
        ]])
    return make_response(ctx.request_id, "\n".join(lines), markup=markup)


def _approve_parts(ctx: CommandContext, calendar_id: str, version_raw: str | None) -> BotResponse:
    cid = strip_invisible(calendar_id or "").strip()
    if not UUID_RE.match(cid):
        return _usage(ctx, "approve")
    raw = strip_invisible(str(version_raw or "")).strip()
    if not raw:
        return _usage(ctx, "approve", "⚠️ Draft version is required: send <code>/approve &lt;calendar_id&gt; &lt;version&gt;</code>.")
    digits = raw.lower()
    if digits.startswith("v"):
        digits = digits[1:]
    if not re.fullmatch(r"[0-9]+", digits) or int(digits) < 1:
        return _usage(ctx, "approve", "⚠️ Invalid draft version: use the positive version number shown with the draft.")
    return _publish_in_process(ctx, cid, int(digits))


def _reject_parts(ctx: CommandContext, calendar_id: str) -> BotResponse:
    cid = strip_invisible(calendar_id or "").strip()
    if not UUID_RE.match(cid):
        return _usage(ctx, "reject")
    ok = repo.reject_draft(cid, ctx.user["user_id"], conn=ctx.conn)
    if not ok:
        return make_response(ctx.request_id, "⛔ Draft not found, not awaiting approval, or not permitted.")
    return make_response(ctx.request_id, f"✅ Draft rejected: {code_chip(cid)}")


def _undo_parts(ctx: CommandContext, ref: str) -> BotResponse:
    from fastapi import HTTPException
    from worker.app import RollbackRequest, rollback

    snapshot_id = repo.resolve_undo_snapshot(ref, ctx.user["user_id"], conn=ctx.conn)
    if not snapshot_id:
        return make_response(ctx.request_id, "⛔ No matching rollback snapshot found for your permitted sites.")
    try:
        result = rollback(RollbackRequest(snapshot_id=UUID(snapshot_id), telegram_user_id=int(ctx.telegram_user_id)))
    except HTTPException as exc:
        return make_response(ctx.request_id, f"⛔ Rollback failed: {_clean_error_detail(exc.detail)}")
    except Exception:
        return make_response(ctx.request_id, "⛔ Rollback failed safely; please try again later.")
    return make_response(ctx.request_id, f"✅ Rolled back snapshot {code_chip(result.get('snapshot_id') or snapshot_id)}.")


def _cmd_approve(ctx: CommandContext, args: str) -> BotResponse:
    parts = args.split()
    if not parts:
        return _usage(ctx, "approve")
    return _approve_parts(ctx, parts[0], parts[1] if len(parts) > 1 else None)


def _cmd_reject(ctx: CommandContext, args: str) -> BotResponse:
    parts = args.split()
    if not parts:
        return _usage(ctx, "reject")
    return _reject_parts(ctx, parts[0])


def _cmd_undo(ctx: CommandContext, args: str) -> BotResponse:
    if not args.strip():
        return _usage(ctx, "undo")
    return _undo_parts(ctx, args)


def _cmd_status(ctx: CommandContext, args: str) -> BotResponse:
    st = repo.get_status_summary(ctx.user, conn=ctx.conn)
    cal = st.get("calendar") or {}
    llm = st.get("llm_month") or {}
    lines = [
        "<b>System Status</b>",
        "Calendar: " + (", ".join(f"{escape_html(k)}={escape_html(v)}" for k, v in cal.items()) or "empty"),
        f"Stuck jobs: <b>{int(st.get('stuck') or 0)}</b>",
        f"Monthly LLM calls: <b>{int(llm.get('calls') or 0)}</b> · tokens: <b>{int(llm.get('tokens') or 0)}</b> · "
        f"fallbacks: <b>{int(llm.get('fallbacks') or 0)}</b> · cost: <b>{escape_html(llm.get('cost_usd') or 0)}</b>",
        f"Monthly token cap (permitted sites): <b>{int(st.get('token_cap') or 0)}</b>",
        f"Unscoped agent tokens: <b>{int(st.get('unscoped_tokens') or 0)}</b> / fallback cap <b>{int(st.get('fallback_token_cap') or 0)}</b>",
    ]
    prov = st.get("provenance") if isinstance(st.get("provenance"), dict) else {}
    lines.append(
        f"Open data gaps: <b>{int(prov.get('open_gaps_count') or 0)}</b> · "
        f"24h blocked/CAPTCHA/429: <b>{int(prov.get('blocked_or_429_24h') or 0)}</b>"
    )
    psi_line = f"PSI status: <b>{escape_html(str(prov.get('psi_state') or 'ok'))}</b>"
    if prov.get("psi_global_used") is not None and prov.get("psi_global_limit") is not None:
        psi_line += f" · global today: <b>{int(prov['psi_global_used'])}/{int(prov['psi_global_limit'])}</b>"
    lines.append(psi_line)
    return make_response(ctx.request_id, "\n".join(lines))


def _cmd_health(ctx: CommandContext, args: str) -> BotResponse:
    parts = args.split()
    if not parts:
        _set_await(ctx, "health")
        return _usage(ctx, "health", "<i>Tip: send the site domain in the next 5 minutes.</i>")
    site, err = _resolve_domain(ctx, "health", args, parts[0])
    if err:
        return err
    result = correlate.compute_site_health(site_id=site["site_id"])
    if not result:
        return make_response(ctx.request_id, "⛔ No health data available for that site.")
    from worker import provenance

    result["provenance"] = provenance.get_site_provenance_summary(
        site["site_id"], tenant_id=site.get("tenant_id"), conn=ctx.conn
    )
    result["backlink_summary"] = repo.get_site_backlink_summary(
        site["site_id"], tenant_id=site.get("tenant_id"), conn=ctx.conn
    )
    result["visibility_summary"] = repo.get_site_visibility_summary(
        site["site_id"], tenant_id=site.get("tenant_id"), conn=ctx.conn
    )
    result["telemetry_summary"] = repo.get_site_telemetry_summary(
        site["site_id"], tenant_id=site.get("tenant_id"), conn=ctx.conn
    )
    result["geo_probe_summary"] = repo.get_site_geo_probe_summary(
        site["site_id"], tenant_id=site.get("tenant_id"), conn=ctx.conn
    )
    result["alerts_summary"] = repo.get_site_alerts_summary(
        site["site_id"], tenant_id=site.get("tenant_id"), conn=ctx.conn
    )
    _touch(ctx, site)
    return make_response(ctx.request_id, composer.format_health_report(result))


def _make_worker_action(ctx: CommandContext, path: str, body: dict, timeout_ms: int, kind_token: str, site: dict) -> BotAction:
    action_id = uuid.uuid4().hex
    token = state.sign_continuation({
        "kind": kind_token,
        "action_id": action_id,
        "request_id": ctx.request_id,
        "update_id": ctx.update_id,
        "site_id": site["site_id"],
        "domain": site["domain"],
        "tenant_id": site.get("tenant_id") or ctx.user.get("tenant_id"),
        "user_id": ctx.user.get("user_id"),
        "chat_id": ctx.chat_id,
        "telegram_user_id": ctx.telegram_user_id,
    })
    return BotAction(
        action_id=action_id,
        kind="worker_http",
        path=path,
        auth="worker_auth",
        run_mode="background",
        timeout_ms=timeout_ms,
        body=body,
        continuation_token=token,
    )


def _cmd_audit(ctx: CommandContext, args: str) -> BotResponse:
    parts = args.split()
    if not parts:
        _set_await(ctx, "audit")
        return _usage(ctx, "audit", "<i>Tip: send the site domain in the next 5 minutes.</i>")
    site, err = _resolve_domain(ctx, "audit", args, parts[0])
    if err:
        return err
    rate = repo.consume_audit_request(
        ctx.user["user_id"], site["domain"], limit=10, record=(ctx.source == "telegram"), conn=ctx.conn
    )
    if not rate["allowed"]:
        return make_response(ctx.request_id, "⚠️ Audit rate limit reached (10 audits per hour). Please try again later.")
    action = _make_worker_action(ctx, "/audit/openaeo", {"domain": site["domain"]}, 90000, "audit_openaeo", site)
    _touch(ctx, site)
    return make_response(ctx.request_id, f"⏳ Running OpenAEO audit for {code_chip(site['domain'])}…", actions=[action])


def _cmd_cro(ctx: CommandContext, args: str) -> BotResponse:
    parts = args.split()
    if not parts:
        _set_await(ctx, "cro")
        return _usage(ctx, "cro", "<i>Tip: send the site domain in the next 5 minutes.</i>")
    site, err = _resolve_domain(ctx, "cro", args, parts[0])
    if err:
        return err
    body = {"domain": site["domain"]}
    extra = [p for p in parts[1:] if p.strip().lower() not in ("refresh", "fresh")]
    if len(parts) > 1 and len(extra) < len(parts) - 1:
        body["refresh"] = True
    if extra:
        body["url"] = " ".join(extra)
    action = _make_worker_action(ctx, "/audit/cro-ux", body, 90000, "audit_cro_ux", site)
    _touch(ctx, site)
    return make_response(ctx.request_id, f"⏳ Running CRO/UX audit for {code_chip(site['domain'])}…", actions=[action])


def _cmd_discover(ctx: CommandContext, args: str) -> BotResponse:
    parts = args.split()
    if not parts:
        _set_await(ctx, "discover")
        return _usage(ctx, "discover", "<i>Tip: send the site domain in the next 5 minutes.</i>")
    site, err = _resolve_domain(ctx, "discover", args, parts[0])
    if err:
        return err
    action = _make_worker_action(ctx, "/discover-subdomains", {"domain": site["domain"]}, 45000, "discover_subdomains", site)
    _touch(ctx, site)
    return make_response(ctx.request_id, f"⏳ Discovering subdomains for {code_chip(site['domain'])}…", actions=[action])


def _webhook_action(ctx: CommandContext, path: str, body: dict, timeout_ms: int = 15000) -> BotAction:
    return BotAction(
        action_id=uuid.uuid4().hex,
        kind="n8n_webhook",
        path=path,
        auth="webhook_header_auth",
        run_mode="background",
        timeout_ms=timeout_ms,
        body=body,
    )


def _cmd_sync(ctx: CommandContext, args: str) -> BotResponse:
    parts = args.split()
    if not parts:
        _set_await(ctx, "sync")
        return _usage(ctx, "sync", "<i>Tip: send the site domain in the next 5 minutes.</i>")
    site, err = _resolve_domain(ctx, "sync", args, parts[0])
    if err:
        return err
    action = _webhook_action(ctx, "/webhook/sync-site-brain", {
        "domain": site["domain"], "requested_by": ctx.user["user_id"], "chat_id": str(ctx.chat_id),
    })
    _touch(ctx, site)
    return make_response(ctx.request_id, f"⏳ Triggered Site Brain sync for {code_chip(site['domain'])}…", actions=[action])


def _cmd_report(ctx: CommandContext, args: str) -> BotResponse:
    parts = args.split()
    if not parts:
        _set_await(ctx, "report")
        return _usage(ctx, "report", "<i>Tip: send the site domain in the next 5 minutes.</i>")
    site, err = _resolve_domain(ctx, "report", args, parts[0])
    if err:
        return err
    action = _webhook_action(ctx, "/webhook/run-audit-report", {
        "domain": site["domain"],
        "site_id": str(site["site_id"]),
        "tenant_id": str(site.get("tenant_id") or ctx.user.get("tenant_id") or ""),
        "chat_id": str(ctx.chat_id),
    })
    _touch(ctx, site)
    return make_response(ctx.request_id, f"⏳ Running full audit report for {code_chip(site['domain'])}…", actions=[action])


def _cmd_research(ctx: CommandContext, args: str) -> BotResponse:
    parts = args.split()
    if not parts:
        return _usage(ctx, "research")
    site, err = _resolve_domain(ctx, "research", args, parts[0])
    if err:
        return err
    action = _webhook_action(ctx, "/webhook/research-calendar", {
        "domain": site["domain"], "topic": " ".join(parts[1:]).strip(),
        "requested_by": ctx.user["user_id"], "chat_id": str(ctx.chat_id),
    })
    _touch(ctx, site)
    return make_response(ctx.request_id, f"⏳ Starting research for {code_chip(site['domain'])}…", actions=[action])


def _cmd_optimize(ctx: CommandContext, args: str) -> BotResponse:
    parts = args.split()
    if len(parts) < 2:
        return _usage(ctx, "optimize")
    site, err = _resolve_domain(ctx, "optimize", args, parts[0])
    if err:
        return err
    target = parts[1]
    instructions = " ".join(parts[2:]).strip()
    action = _webhook_action(ctx, "/webhook/onpage-optimize", {
        "domain": site["domain"], "target": target, "mode": "context",
        "instructions": instructions, "chat_id": str(ctx.chat_id),
    })
    _touch(ctx, site)
    return make_response(ctx.request_id, f"⏳ Starting page optimization for {code_chip(site['domain'])}…", actions=[action])


def _cmd_addsite(ctx: CommandContext, args: str) -> BotResponse:
    return onboarding.start_addsite(ctx.conn, ctx.user, ctx.chat_id, ctx.telegram_user_id, ctx.request_id)


def _cmd_editsite(ctx: CommandContext, args: str) -> BotResponse:
    parts = args.split()
    if not parts:
        return _usage(ctx, "editsite")
    return onboarding.start_editsite(ctx.conn, ctx.user, ctx.chat_id, ctx.telegram_user_id, parts[0], ctx.request_id)


def _cmd_cancel(ctx: CommandContext, args: str) -> BotResponse:
    return onboarding.cancel(ctx.conn, ctx.chat_id, ctx.telegram_user_id, ctx.request_id, user=ctx.user)


def _parse_optional_site_prefix(
    ctx: CommandContext,
    raw: str,
    *,
    require_colon_in_rest: bool,
) -> tuple[dict[str, Any] | None, str, BotResponse | None]:
    parts = raw.split(None, 1)
    if len(parts) < 2:
        return None, raw, None
    head, rest = parts[0], parts[1].strip()
    if require_colon_in_rest:
        head_no_scheme = re.sub(r"^https?://", "", head, flags=re.I)
        if ":" in head_no_scheme or ":" not in rest:
            return None, raw, None
    res = site_resolver.resolve_site(ctx.permitted_sites, head, last_site_id=None)
    if res.kind == "resolved" and res.site_id:
        site = _site_by_id(ctx.permitted_sites, res.site_id)
        if site:
            return site, rest, None
    if res.kind == "unpermitted_domain":
        return None, raw, make_response(ctx.request_id, "⛔ Not authorized for that site.")
    return None, raw, None


def _cmd_memory(ctx: CommandContext, args: str) -> BotResponse:
    tenant_id = str(ctx.user.get("tenant_id") or "")
    user_id = str(ctx.user.get("user_id") or "")
    cleaned = strip_invisible(args or "").strip()
    if cleaned.lower() == "clear":
        if repo.is_viewer(ctx.user):
            return make_response(ctx.request_id, VIEWER_DENY_HTML, telemetry={"viewer_blocked": True})
        deleted = state.clear_bot_memories(ctx.conn, tenant_id, user_id)
        noun = "memory" if deleted == 1 else "memories"
        return make_response(ctx.request_id, f"✅ Cleared <b>{deleted}</b> saved {noun}.")
    rows = state.get_bot_memories(
        ctx.conn, tenant_id, user_id, limit=state.MEMORY_LIMIT, include_all_sites=True,
    )
    site_domains = {
        str(s.get("site_id")): str(s.get("domain") or "")
        for s in (ctx.permitted_sites or [])
        if isinstance(s, dict) and s.get("site_id")
    }
    lines: list[str] = []
    for row in rows:
        sid = row.get("site_id")
        if sid:
            domain = site_domains.get(str(sid))
            if not domain:
                continue
            lines.append(f"• {code_chip(domain)} {code_chip(row['key'])}: {escape_html(row['value'])}")
        else:
            lines.append(f"• {code_chip(row['key'])}: {escape_html(row['value'])}")
    if not lines:
        return make_response(ctx.request_id, "No saved memories.")
    return make_response(ctx.request_id, "\n".join([f"<b>Saved Memories ({len(lines)})</b>", *lines]))


def _cmd_remember(ctx: CommandContext, args: str) -> BotResponse:
    cleaned = strip_invisible(args or "").strip()
    if not cleaned:
        return _usage(ctx, "remember")
    site, body, err = _parse_optional_site_prefix(ctx, cleaned, require_colon_in_rest=True)
    if err is not None:
        return err
    if ":" not in body:
        return _usage(ctx, "remember")
    raw_key, raw_val = body.split(":", 1)
    raw_key = raw_key.strip()
    raw_val = raw_val.strip()
    if not raw_key or not raw_val:
        return _usage(ctx, "remember")
    tenant_id = str(ctx.user.get("tenant_id") or "")
    user_id = str(ctx.user.get("user_id") or "")
    try:
        saved = state.remember_bot_memory(
            ctx.conn,
            tenant_id,
            user_id,
            raw_key,
            raw_val,
            site_id=site["site_id"] if site else None,
            source="user",
        )
    except ValueError as exc:
        msg = str(exc)
        if "secret" in msg.lower():
            return make_response(
                ctx.request_id,
                "⛔ Cannot store secrets, tokens, or passwords in memory.",
                telemetry={"sensitive": True},
            )
        return _usage(ctx, "remember", f"⚠️ {escape_html(msg)}")
    if site:
        _touch(ctx, site)
        scope = code_chip(site["domain"])
    else:
        scope = "<b>user</b>"
    return make_response(
        ctx.request_id,
        f"✅ Saved memory {code_chip(saved['key'])} (scope: {scope}): {escape_html(saved['value'])}",
    )


def _cmd_forget(ctx: CommandContext, args: str) -> BotResponse:
    cleaned = strip_invisible(args or "").strip()
    if not cleaned:
        return _usage(ctx, "forget")
    site, key_raw, err = _parse_optional_site_prefix(ctx, cleaned, require_colon_in_rest=False)
    if err is not None:
        return err
    try:
        norm_key = state._normalize_memory_key(key_raw)
    except ValueError:
        return _usage(ctx, "forget")
    tenant_id = str(ctx.user.get("tenant_id") or "")
    user_id = str(ctx.user.get("user_id") or "")
    deleted = state.forget_bot_memory(
        ctx.conn,
        tenant_id,
        user_id,
        norm_key,
        site_id=site["site_id"] if site else None,
    )
    scope = code_chip(site["domain"]) if site else "<b>user</b>"
    if deleted:
        return make_response(ctx.request_id, f"✅ Forgot memory {code_chip(norm_key)} (scope: {scope}).")
    return make_response(ctx.request_id, f"Memory {code_chip(norm_key)} (scope: {scope}) was not found.")


_HANDLERS = {
    "help": _cmd_help,
    "sites": _cmd_sites,
    "addsite": _cmd_addsite,
    "editsite": _cmd_editsite,
    "cancel": _cmd_cancel,
    "discover": _cmd_discover,
    "cro": _cmd_cro,
    "health": _cmd_health,
    "report": _cmd_report,
    "audit": _cmd_audit,
    "queue": _cmd_queue,
    "pending": _cmd_pending,
    "approve": _cmd_approve,
    "reject": _cmd_reject,
    "draft": _cmd_draft,
    "optimize": _cmd_optimize,
    "sync": _cmd_sync,
    "research": _cmd_research,
    "status": _cmd_status,
    "undo": _cmd_undo,
    "memory": _cmd_memory,
    "remember": _cmd_remember,
    "forget": _cmd_forget,
}


def dispatch(ctx: CommandContext, cmd: str, args: str) -> BotResponse:
    cmd = str(cmd or "").strip().lower()
    if repo.is_viewer(ctx.user) and cmd not in VIEWER_ALLOWED_COMMANDS:
        return make_response(ctx.request_id, VIEWER_DENY_HTML, telemetry={"viewer_blocked": True})
    handler = _HANDLERS.get(cmd)
    if handler is None:
        return make_response(
            ctx.request_id,
            f"Unknown command <code>/{escape_html(cmd)}</code>. Send <code>/help</code> to see available commands.",
        )
    return handler(ctx, strip_invisible(args or "").strip())


def callback_action(ctx: CommandContext, action: str, parts: list[str]) -> BotResponse:
    if repo.is_viewer(ctx.user):
        return make_response(ctx.request_id, VIEWER_DENY_HTML, telemetry={"viewer_blocked": True})
    action = str(action or "")
    if action in ("approve", "confirm_approve"):
        if len(parts) < 2:
            return _usage(ctx, "approve")
        return _approve_parts(ctx, parts[1], parts[2] if len(parts) > 2 else None)
    if action in ("reject", "confirm_reject"):
        if len(parts) < 2:
            return _usage(ctx, "reject")
        return _reject_parts(ctx, parts[1])
    if action in ("undo", "confirm_undo"):
        if len(parts) < 2:
            return _usage(ctx, "undo")
        return _undo_parts(ctx, ":".join(parts[1:]))
    if action == "cro_opt":
        domain = parts[1] if len(parts) > 1 else ""
        target = ":".join(parts[2:]) if len(parts) > 2 else "/"
        return dispatch(ctx, "optimize", f"{domain} {target} Apply top CRO, CTA & UX improvements from latest /cro audit")
    return make_response(ctx.request_id, "Unknown action.")


__all__ = [
    "CommandContext",
    "UUID_RE",
    "VIEWER_ALLOWED_COMMANDS",
    "VIEWER_DENY_HTML",
    "callback_action",
    "dispatch",
    "empty_response",
    "make_response",
    "picker_markup",
    "picker_response",
]
