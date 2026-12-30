"""Bot update and action-result orchestration with dedupe, RBAC, routing and continuations."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import psycopg2

from worker.bot import agent, commands, composer, onboarding, registry, repo, site_resolver, state
from worker.bot.commands import CommandContext, make_response, picker_markup, picker_response, _site_by_id
from worker.bot.models import (
    BotAction,
    BotActionResultRequest,
    BotHandleRequest,
    BotResponse,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from worker.bot.sanitize import normalize_domain, redact_secrets, strip_bot_mention, strip_invisible
from worker.bot.telegram_fmt import code_chip

_SOURCE_PREFIX = {"telegram": "tg", "shadow": "sh", "fixture": "fx"}
_PENDING_TTL_SECONDS = 300
_SLASH_RE = __import__("re").compile(r"^/([a-z0-9_]+)(?:@[A-Za-z0-9_]+)?(?:\s+(.*))?$", __import__("re").I)
_ONBOARD_CALLBACKS = {
    "confirm_addsite", "confirm_editsite", "confirm_cancel", "onb_plat",
    "add_sub", "sub_toggle", "sub_continue", "sub_skip",
}
_ACTION_CALLBACKS = {"approve", "confirm_approve", "reject", "confirm_reject", "undo", "confirm_undo", "cro_opt"}


def _fresh_seconds(ts, ttl_seconds: int) -> bool:
    if ts is None:
        return False
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except Exception:
            return False
    if not isinstance(ts, datetime):
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - ts.astimezone(timezone.utc)).total_seconds()
    return 0 <= age <= ttl_seconds


def _ctx(conn, user, permitted, chat_id, tg_uid, source, request_id, update_id) -> CommandContext:
    return CommandContext(
        conn=conn, user=user, permitted_sites=permitted, chat_id=int(chat_id),
        telegram_user_id=int(tg_uid), source=source, request_id=request_id, update_id=int(update_id),
    )


def _parse_mention_text(raw: str | None) -> str:
    return strip_bot_mention(strip_invisible(raw or ""))


def _extract_identity(req: BotHandleRequest):
    if req.callback_query is not None:
        cb = req.callback_query
        tg_uid = int(cb.from_.id)
        chat_id = int(cb.message.chat.id) if cb.message is not None else None
        return tg_uid, chat_id, "", strip_invisible(cb.data or ""), cb.id
    msg = req.message
    if msg is None or msg.from_ is None:
        return None, None, "", "", None
    return int(msg.from_.id), int(msg.chat.id), _parse_mention_text(msg.text or msg.caption or ""), "", None


def _pick_site(permitted, site_id):
    return _site_by_id(permitted, str(site_id or ""))


_VIEWER_READ_ONLY_NOTICE = (
    "⛔ Read-only viewer accounts cannot use free-text AI or mutating actions. "
    "Allowed commands: <code>/help</code>, <code>/sites</code>, <code>/health</code>, "
    "<code>/status</code>, <code>/queue</code>, <code>/pending</code>, <code>/memory</code>."
)


def _extract_quoted_text(req: BotHandleRequest) -> str:
    msg = req.message
    if msg is None or msg.reply_to_message is None:
        return ""
    reply = msg.reply_to_message
    return redact_secrets(strip_invisible(reply.text or reply.caption or "").strip()[:2000])


def _handle_natural_text(
    conn, ctx: CommandContext, permitted, text: str, active_last: str | None,
    quoted_text: str | None = None,
) -> BotResponse:
    if repo.is_viewer(ctx.user):
        return make_response(ctx.request_id, _VIEWER_READ_ONLY_NOTICE, telemetry={"viewer_blocked": True})
    return agent.run_agent(
        conn, ctx, permitted, strip_invisible(text or "").strip(),
        active_last=active_last, quoted_text=quoted_text,
    )


def _handle_site_pick(conn, request_id, user, permitted, ctx, chat_id, tg_uid, parts):
    sid = parts[1] if len(parts) > 1 else ""
    site = _pick_site(permitted, sid)
    if site is None:
        return make_response(request_id, "⛔ Not authorized for that site.", answer_callback="Not authorized")
    session = state.get_session(conn, chat_id, tg_uid)
    if not (
        session is not None
        and session.get("mode") == "site_picker"
        and _fresh_seconds(session.get("updated_at"), _PENDING_TTL_SECONDS)
    ):
        if session and session.get("mode") == "site_picker" and not repo.is_viewer(user):
            state.clear_session_mode(conn, chat_id, tg_uid)
        return make_response(
            request_id,
            "⚠️ That site selection expired. Please send your request again.",
            answer_callback="Expired",
        )
    payload = dict(session.get("payload") or {})
    if repo.is_viewer(user):
        cmd_name = str(payload.get("command") or "").strip().lower()
        if payload.get("kind") in ("agent", "qa") or cmd_name not in commands.VIEWER_ALLOWED_COMMANDS:
            return make_response(
                request_id,
                commands.VIEWER_DENY_HTML,
                answer_callback="Read-only",
                telemetry={"viewer_blocked": True},
            )
    state.clear_session_mode(conn, chat_id, tg_uid)
    state.record_site_context(
        conn, chat_id, tg_uid, site["site_id"], str(site.get("domain") or ""), "site_picker",
    )
    kind = payload.get("kind")
    if kind in ("agent", "qa"):
        question = str(payload.get("raw_text") or "").strip()
        if question:
            resp = agent.run_agent(
                conn, ctx, permitted, question,
                active_last=str(site["site_id"]), chosen_site=site, record_user=False,
            )
            resp.answer_callback = "Selected"
            return resp
        return make_response(
            request_id,
            f"Selected {code_chip(site['domain'])}. Ask a question or send <code>/help</code>.",
            answer_callback="Selected",
        )
    if payload.get("command"):
        original = str(payload.get("args") or "")
        tokens = original.split()
        extra = " ".join(tokens[1:]) if len(tokens) > 1 else ""
        new_args = site["domain"] + (f" {extra}" if extra else "")
        resp = commands.dispatch(ctx, str(payload["command"]), new_args)
        resp.answer_callback = "Selected"
        return resp
    return make_response(
        request_id,
        f"Selected {code_chip(site['domain'])}. Ask a question or send <code>/help</code>.",
        answer_callback="Selected",
    )


def _handle_callback(conn, request_id, user, permitted, ctx, chat_id, tg_uid, cb_data):
    parts = [p for p in cb_data.split(":")]
    action = parts[0] if parts else ""
    answer = "OK"
    if repo.is_viewer(user):
        if action == "site_pick":
            session = state.get_session(conn, chat_id, tg_uid)
            payload = dict((session or {}).get("payload") or {})
            cmd_name = str(payload.get("command") or "").strip().lower()
            if (
                session is not None
                and session.get("mode") == "site_picker"
                and _fresh_seconds(session.get("updated_at"), _PENDING_TTL_SECONDS)
                and payload.get("kind") not in ("agent", "qa")
                and cmd_name in commands.VIEWER_ALLOWED_COMMANDS
            ):
                return _handle_site_pick(conn, request_id, user, permitted, ctx, chat_id, tg_uid, parts)
        return make_response(
            request_id,
            commands.VIEWER_DENY_HTML,
            answer_callback="Read-only",
            telemetry={"viewer_blocked": True},
        )
    if action == "site_pick":
        return _handle_site_pick(conn, request_id, user, permitted, ctx, chat_id, tg_uid, parts)
    if action in _ONBOARD_CALLBACKS:
        onboard_row = repo.get_onboarding_state(chat_id, conn=conn)
        resp = onboarding.handle_callback(conn, user, chat_id, tg_uid, onboard_row, action, parts, request_id)
        resp.answer_callback = answer
        return resp
    if action in _ACTION_CALLBACKS:
        resp = commands.callback_action(ctx, action, parts)
        resp.answer_callback = answer
        return resp
    return make_response(request_id, "Unknown callback.", answer_callback="Unsupported")


def _handle_update_dispatch(conn, req: BotHandleRequest, request_id: str) -> BotResponse:
    tg_uid, chat_id, text, cb_data, cb_id = _extract_identity(req)
    if tg_uid is None:
        return make_response(request_id, "⛔ Unauthorized update.")
    user = repo.get_user_by_telegram(tg_uid, conn=conn)
    if user is None or not user.get("is_active"):
        return make_response(request_id, "⛔ Unauthorized.")
    if chat_id is None:
        chat_id = int(user.get("telegram_chat_id") or tg_uid)
    permitted = repo.get_permitted_sites(user, conn=conn)
    ctx = _ctx(conn, user, permitted, chat_id, tg_uid, req.source, request_id, req.update_id)

    if cb_data:
        return _handle_callback(conn, request_id, user, permitted, ctx, chat_id, tg_uid, cb_data)

    slash = _SLASH_RE.match(text or "")
    viewer = repo.is_viewer(user)
    if viewer:
        if slash:
            cmd = slash.group(1).lower()
            args = (slash.group(2) or "").strip()
            if cmd not in commands.VIEWER_ALLOWED_COMMANDS:
                return make_response(request_id, commands.VIEWER_DENY_HTML, telemetry={"viewer_blocked": True})
            return commands.dispatch(ctx, cmd, args)
        session = state.get_session(conn, chat_id, tg_uid)
        if not (
            session is not None
            and session.get("mode") == "await_arg"
            and _fresh_seconds(session.get("updated_at"), _PENDING_TTL_SECONDS)
            and str(session.get("step") or "") in commands.VIEWER_ALLOWED_COMMANDS
        ):
            return make_response(request_id, _VIEWER_READ_ONLY_NOTICE, telemetry={"viewer_blocked": True})

    onboard_row = repo.get_onboarding_state(chat_id, conn=conn) if not viewer else None
    active_onboard = bool(onboard_row and str(onboard_row.get("mode") or "") in ("add", "edit"))

    if slash:
        cmd = slash.group(1).lower()
        args = (slash.group(2) or "").strip()
        if active_onboard and cmd != "cancel":
            return onboarding.handle_text(conn, user, chat_id, tg_uid, onboard_row, text, request_id)
        state.clear_session_mode(conn, chat_id, tg_uid)
        if cmd == "cancel":
            return onboarding.cancel(conn, chat_id, tg_uid, request_id, user=user)
        return commands.dispatch(ctx, cmd, args)

    if active_onboard:
        return onboarding.handle_text(conn, user, chat_id, tg_uid, onboard_row, text, request_id)

    session = state.get_session(conn, chat_id, tg_uid)
    if session and str(session.get("mode") or "") in ("await_arg", "site_picker"):
        if not _fresh_seconds(session.get("updated_at"), _PENDING_TTL_SECONDS):
            state.clear_session_mode(conn, chat_id, tg_uid)
            session = None
    if session and session.get("mode") == "site_picker":
        # A new free-text message supersedes a stale picker. The agent will ask again
        # with fresh RBAC buttons if the message still needs a site.
        state.clear_session_mode(conn, chat_id, tg_uid)
        session = None
    if session and session.get("mode") == "await_arg":
        step = str(session.get("step") or "")
        payload = session.get("payload") or {}
        if step in registry.COMMANDS and registry.COMMANDS[step].pending_single_domain:
            if int(payload.get("telegram_user_id") or 0) not in (0, int(tg_uid)):
                state.clear_session_mode(conn, chat_id, tg_uid)
            else:
                active_last = state.get_active_last_site(conn, chat_id, tg_uid)
                res = site_resolver.resolve_site(permitted, text, last_site_id=active_last)
                if res.kind == "resolved" and res.site_id:
                    site = _pick_site(permitted, res.site_id)
                    state.clear_session_mode(conn, chat_id, tg_uid)
                    if site:
                        tokens = (text or "").split()
                        extra = " ".join(tokens[1:]) if len(tokens) > 1 else ""
                        args = site["domain"] + (f" {extra}" if extra else "")
                        return commands.dispatch(ctx, step, args)
                state.clear_session_mode(conn, chat_id, tg_uid)
                if not permitted:
                    return make_response(request_id, "⛔ No permitted active sites for your account.")
                candidates = res.candidates if res.kind == "ambiguous" and res.candidates else [
                    site_resolver.PermittedSite(**{k: s.get(k) for k in ("site_id", "domain", "aliases") if s.get(k) is not None})
                    for s in permitted
                ]
                pending = {"command": step, "args": "", "candidates": [c.site_id for c in candidates]}
                return picker_response(
                    ctx, candidates,
                    f"🔎 Choose a permitted site for <code>/{step}</code>:",
                    pending=pending,
                )

    active_last = state.get_active_last_site(conn, chat_id, tg_uid)
    return _handle_natural_text(
        conn, ctx, permitted, text, active_last,
        quoted_text=_extract_quoted_text(req),
    )


def _handle_update_impl(conn, req: BotHandleRequest, request_id: str) -> BotResponse:
    tg_uid, chat_id, text, cb_data, _cb_id = _extract_identity(req)
    active_onboard_before = False
    if chat_id is not None and not cb_data:
        try:
            onboard_before = repo.get_onboarding_state(int(chat_id), conn=conn)
            active_onboard_before = bool(onboard_before and str(onboard_before.get("mode") or "") in ("add", "edit"))
        except Exception:
            active_onboard_before = False
    resp = _handle_update_dispatch(conn, req, request_id)
    try:
        if (text or cb_data) and tg_uid is not None and chat_id is not None:
            first_chunk = str(resp.reply_chunks[0].text or "") if resp.reply_chunks else ""
            tel = resp.telemetry or {}
            slash = _SLASH_RE.match(text or "")
            cmd = slash.group(1).lower() if slash else ""
            skip_history = (
                active_onboard_before
                or bool(tel.get("onboarding"))
                or bool(tel.get("sensitive"))
                or bool(tel.get("viewer_blocked"))
                or tel.get("agent_mode") == "tool_loop"
                or cmd in ("addsite", "editsite", "cancel", "remember")
                or first_chunk.startswith("⛔ Unauthorized")
            )
            if not skip_history and text and not cb_data:
                state.safe_append_recent_turn(conn, int(chat_id), int(tg_uid), "user", text)
                assistant_text = "\n".join(
                    str(chunk.text or "") for chunk in (resp.reply_chunks or [])
                    if isinstance(chunk.text, str) and chunk.text.strip()
                )
                if assistant_text.strip():
                    state.safe_append_recent_turn(conn, int(chat_id), int(tg_uid), "assistant", assistant_text)
                state.safe_refresh_conversation_summary(conn, int(chat_id), int(tg_uid))
    except Exception:
        pass
    return resp


def handle_update(req: BotHandleRequest, conn=None) -> BotResponse:
    request_id = uuid.uuid4().hex
    source = req.source or "telegram"
    prefix = _SOURCE_PREFIX.get(source, "tg")
    key = f"{prefix}:{int(req.update_id)}"
    inbox_source = str(source)
    inbox_update_id = int(req.update_id)
    own = conn is None
    c = psycopg2.connect("") if own else conn
    claimed = False
    try:
        if state.get_inbox_status(c, inbox_source, inbox_update_id) == "done":
            if own:
                c.commit()
            return BotResponse(request_id=request_id)
        if not state.claim_dedupe(c, key):
            if own:
                c.commit()
            return BotResponse(request_id=request_id)
        claimed = True
        if own:
            # Release the dedupe row lock before running external LLM/HTTP work.
            c.commit()
        resp = _handle_update_impl(c, req, request_id)
        state.mark_dedupe_done(c, key)
        state.mark_inbox_done(c, inbox_source, inbox_update_id)
        if own:
            c.commit()
        return resp
    except Exception as exc:
        if own:
            c.rollback()
        if claimed:
            try:
                state.release_dedupe(c, key)
                state.mark_inbox_retry_or_failed(
                    c, inbox_source, inbox_update_id, f"{type(exc).__name__}: {exc}",
                )
                if own:
                    c.commit()
            except Exception:
                if own:
                    try:
                        c.rollback()
                    except Exception:
                        pass
        raise
    finally:
        if own:
            c.close()


def _safe_failure(request_id: str, message: str) -> BotResponse:
    return make_response(request_id, message)


def _record_action_result_turn(conn, token: dict, resp: BotResponse) -> None:
    chat_id = token.get("chat_id")
    tg_uid = token.get("telegram_user_id")
    if chat_id is None or tg_uid is None:
        return
    text = "\n".join(str(chunk.text or "") for chunk in (resp.reply_chunks or []) if str(chunk.text or "").strip()).strip()
    if not text:
        return
    state.safe_append_recent_turn(
        conn, int(chat_id), int(tg_uid), "assistant", text,
        max_turns=state.RECENT_TURNS_MAX, max_chars=4000,
    )
    state.safe_refresh_conversation_summary(conn, int(chat_id), int(tg_uid))


def handle_action_result(req: BotActionResultRequest, conn=None) -> BotResponse:
    request_id = uuid.uuid4().hex
    key = f"act:{req.action_id}"
    own = conn is None
    c = psycopg2.connect("") if own else conn
    try:
        token = state.verify_continuation(req.continuation_token)
        if not isinstance(token, dict) or str(token.get("action_id") or "") != str(req.action_id):
            return _safe_failure(request_id, "⚠️ Action continuation is invalid or expired. Please retry the command.")
        if not state.claim_dedupe(c, key):
            if own:
                c.commit()
            return BotResponse(request_id=request_id)
        kind = str(token.get("kind") or "")
        chat_id = token.get("chat_id")
        if req.status != "ok":
            if kind == "provision_site" and chat_id is not None:
                repo.delete_onboarding_state(int(chat_id), conn=c)
            if kind == "audit_openaeo":
                err_reason = (req.error.message if req.error else f"probe failed ({req.status})")
                report = {"domain": token.get("domain"), "error": err_reason, "homepage": {"status": "unverified"}}
                resp = make_response(request_id, composer.format_audit_report(report, domain=str(token.get("domain") or "")))
            else:
                resp = _safe_failure(request_id, f"⚠️ Request did not complete ({req.status}). Please try again later.")
            _record_action_result_turn(c, token, resp)
            state.mark_dedupe_done(c, key)
            if own:
                c.commit()
            return resp

        response = req.response if isinstance(req.response, dict) else {}
        if kind == "audit_openaeo":
            html = composer.format_audit_report(response, domain=str(token.get("domain") or ""))
            resp = make_response(request_id, html)
        elif kind == "audit_cro_ux":
            domain = str(token.get("domain") or response.get("domain") or "")
            html = composer.format_cro_report(response, domain=domain)
            target = str(response.get("url") or response.get("url_canonical") or "/")
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Optimize CRO", callback_data=composer.make_cro_opt_callback(domain, target))
            ]])
            resp = make_response(request_id, html, markup=markup)
        elif kind == "discover_subdomains":
            domain = str(token.get("domain") or "")
            html, buttons = composer.format_discover_report(response, domain=domain)
            markup = None
            if buttons:
                markup = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=label, callback_data=cb)] for label, cb in buttons[:8]
                ])
            resp = make_response(request_id, html, markup=markup)
        elif kind == "provision_site":
            site_id = response.get("site_id")
            error = response.get("error")
            site = repo.get_site(str(site_id), conn=c) if site_id and not error else None
            tenant_ok = bool(site and str(site.get("tenant_id")) == str(token.get("tenant_id") or ""))
            domain_ok = bool(site and normalize_domain(site.get("domain")) == normalize_domain(str(token.get("domain") or "")))
            if site and tenant_ok and domain_ok:
                requester_id = str(token.get("user_id") or "")
                existed = bool(token.get("site_existed")) or bool(token.get("existing_site_id"))
                claimed_existing_id = str(token.get("existing_site_id") or "")
                if existed and (
                    (claimed_existing_id and claimed_existing_id != str(site["site_id"]))
                    or not repo.can_reprovision_site(requester_id, site["site_id"], conn=c)
                ):
                    if chat_id is not None:
                        repo.delete_onboarding_state(int(chat_id), conn=c)
                    resp = _safe_failure(
                        request_id,
                        "⛔ Re-provisioning this existing site requires a tenant owner/admin "
                        "or approval access on the site.",
                    )
                else:
                    aliases = token.get("aliases") or []
                    if aliases:
                        repo.update_site_aliases(site["site_id"], aliases, conn=c)
                    if requester_id:
                        repo.grant_user_site_access(requester_id, site["site_id"], conn=c)
                    if chat_id is not None:
                        repo.delete_onboarding_state(int(chat_id), conn=c)
                    wf02 = BotAction(
                        action_id=uuid.uuid4().hex,
                        kind="n8n_webhook",
                        path="/webhook/sync-site-brain",
                        auth="webhook_header_auth",
                        run_mode="background",
                        timeout_ms=15000,
                        body={"domain": site["domain"]},
                    )
                    resp = make_response(
                        request_id,
                        f"✅ Provisioned {code_chip(site['domain'])} and triggered initial Site Brain sync.",
                        actions=[wf02],
                    )
            else:
                if chat_id is not None:
                    repo.delete_onboarding_state(int(chat_id), conn=c)
                resp = _safe_failure(request_id, "⛔ Provisioning failed: the created site could not be verified for this tenant.")
        else:
            resp = _safe_failure(request_id, "⚠️ Unknown action continuation.")
        _record_action_result_turn(c, token, resp)
        state.mark_dedupe_done(c, key)
        if own:
            c.commit()
        return resp
    except Exception:
        if own:
            c.rollback()
        raise
    finally:
        if own:
            c.close()


__all__ = ["handle_action_result", "handle_update"]