"""End-to-end worker tests against a REAL Postgres (no store mocks).

Why this exists: the unit tests mock the store, so a CHECK constraint that rejected the
'publishing' and 'rolled_back' statuses went unnoticed. Run with:
    RUN_DB_TESTS=1 PGHOST=localhost PGUSER=<superuser> PGPASSWORD=... pytest tests/test_db_integration.py
"""
import os
import pathlib
import uuid

import httpx
import psycopg2
import pytest
from fastapi.testclient import TestClient

from adapters.base import Adapter, Capabilities, PlatformError, UncertainOutcome
from worker import app as worker_app
from worker import store
from worker.bot import commands
from worker.bot.commands import CommandContext

pytestmark = pytest.mark.skipif(os.environ.get("RUN_DB_TESTS") != "1", reason="set RUN_DB_TESTS=1 to run")

ROOT = pathlib.Path(__file__).resolve().parent.parent
TOKEN = "t" * 32
HDR = {"Authorization": f"Bearer {TOKEN}"}


class FakeAdapter(Adapter):
    platform = "wordpress"
    capabilities = Capabilities(True, True, True, True)
    external_id_prefix = "wp_"
    mode = "ok"
    published_html = None

    def __init__(self, *a):
        pass

    def sync(self):
        return []

    def snapshot(self, external_id):
        return {"external_id": external_id, "action_type": "update", "url": "u", "slug": "s", "prior_title": "old"}

    def publish(self, draft):
        FakeAdapter.published_html = draft["body_html"]
        if FakeAdapter.mode == "timeout":
            raise PlatformError("WordPress publish: ConnectTimeout")
        if FakeAdapter.mode == "uncertain":
            raise UncertainOutcome("WordPress publish: ReadTimeout after the request was sent; it may have been applied")
        if FakeAdapter.mode == "boom":
            raise httpx.ReadError("unwrapped")
        return {"external_id": "wp_posts_1", "published_url": "https://a.example/p", "action_type": "create"}

    def undo(self, snapshot):
        if FakeAdapter.mode == "undo_fail":
            raise PlatformError("WordPress undo: HTTP 500")


@pytest.fixture(scope="module")
def dbname():
    prev_pgdb = os.environ.get("PGDATABASE")
    admin = psycopg2.connect(dbname="postgres")
    admin.autocommit = True
    name = f"seo_test_{uuid.uuid4().hex[:8]}"
    admin.cursor().execute(f"CREATE DATABASE {name}")
    conn = psycopg2.connect(dbname=name)
    conn.autocommit = True
    cur = conn.cursor()
    # Roles are cluster-wide; create them if missing so migrations 004/005 run their role branches.
    cur.execute("""DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_app') THEN CREATE ROLE seo_app NOLOGIN; END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_worker') THEN CREATE ROLE seo_worker NOLOGIN; END IF;
    END $$""")
    cur.execute((ROOT / "db/schema.sql").read_text())
    cur.execute((ROOT / "db/seed_alert_profiles.sql").read_text())
    for m in sorted((ROOT / "db/migrations").glob("*.sql")):   # must be re-runnable on top of schema.sql
        cur.execute(m.read_text())
    conn.close()
    os.environ["PGDATABASE"] = name
    try:
        yield name
    finally:
        try:
            if prev_pgdb is None:
                os.environ.pop("PGDATABASE", None)
            else:
                os.environ["PGDATABASE"] = prev_pgdb
            assert os.environ.get("PGDATABASE") == prev_pgdb
        finally:
            admin.cursor().execute(f"DROP DATABASE {name} WITH (FORCE)")
            admin.close()


@pytest.fixture
def env(dbname, monkeypatch):
    monkeypatch.setenv("WORKER_TOKEN", TOKEN)
    FakeAdapter.mode = "ok"
    monkeypatch.setattr(worker_app, "get_adapter", lambda *a: FakeAdapter())
    monkeypatch.setattr(worker_app.store, "load_site", lambda _: {"domain": "a.example", "platform_adapter": "wordpress", "credentials": {"x": 1}})
    conn = psycopg2.connect(dbname=dbname)
    conn.autocommit = True
    cur = conn.cursor()

    def one(sql, *args):
        cur.execute(sql, args)
        return cur.fetchone()[0]

    cur.execute("TRUNCATE tenants CASCADE")   # tenants -> users, sites -> calendar, snapshots
    tenant = one("INSERT INTO tenants(name) VALUES ('t') RETURNING tenant_id")
    other_tenant = one("INSERT INTO tenants(name) VALUES ('other') RETURNING tenant_id")
    site = one("INSERT INTO sites(tenant_id,domain,platform_adapter,telegram_approval_chat_id) VALUES (%s,%s,'wordpress',1) RETURNING site_id",
               tenant, f"{uuid.uuid4().hex[:8]}.example")

    def user(tg, role="editor", can_approve=True, tenant_id=None, site_id=None):
        uid = one("INSERT INTO users(tenant_id,telegram_user_id,role) VALUES (%s,%s,%s) RETURNING user_id", tenant_id or tenant, tg, role)
        cur.execute("INSERT INTO user_site_access(user_id,site_id,can_approve) VALUES (%s,%s,%s)", (uid, site_id or site, can_approve))
        return uid

    editor = user(1001)
    user(1002, role="viewer")
    user(1003, can_approve=False)
    other_site = one("INSERT INTO sites(tenant_id,domain,platform_adapter,telegram_approval_chat_id) VALUES (%s,%s,'wordpress',1) RETURNING site_id",
                     other_tenant, f"{uuid.uuid4().hex[:8]}.example")
    user(2001, tenant_id=other_tenant, site_id=other_site)

    def draft(status="awaiting_approval", version=2):
        return one("INSERT INTO content_calendar(site_id,language,asset_type,target_keyword,target_slug,scheduled_date,status,draft_version,draft_title,draft_body_html) "
                   "VALUES (%s,'en','blog_post',%s,'slug',CURRENT_DATE,%s,%s,'T','<p>hi</p><script>alert(1)</script>') RETURNING calendar_id",
                   site, uuid.uuid4().hex, status, version)

    def status(cid):
        return one("SELECT status FROM content_calendar WHERE calendar_id=%s", cid)

    yield type("Env", (), dict(cur=cur, one=one, draft=draft, status=status, editor=editor, client=TestClient(worker_app.app)))
    conn.close()


def publish(env, cid, tg=1001, version=2):
    return env.client.post("/publish", headers=HDR, json={"calendar_id": str(cid), "telegram_user_id": tg, "draft_version": version})


def test_publish_succeeds_records_approver_and_sanitizes(env):
    cid = env.draft()
    r = publish(env, cid)
    assert r.status_code == 200, r.text
    assert env.status(cid) == "published"
    assert env.one("SELECT approved_by_user_id FROM content_calendar WHERE calendar_id=%s", cid) == env.editor
    assert "<script" not in FakeAdapter.published_html


@pytest.mark.parametrize("tg", [1002, 1003, 2001, 9999])  # viewer, can_approve=false, other tenant, unknown
def test_unauthorized_users_cannot_publish(env, tg):
    cid = env.draft()
    assert publish(env, cid, tg=tg).status_code == 403
    assert env.status(cid) == "awaiting_approval"


def test_stale_draft_version_is_rejected(env):
    cid = env.draft(version=3)
    assert publish(env, cid, version=2).status_code == 409
    assert env.status(cid) == "awaiting_approval"


@pytest.mark.parametrize("mode", ["timeout", "boom"])
def test_adapter_failures_revert_to_awaiting_approval(env, mode):
    FakeAdapter.mode = mode
    cid = env.draft()
    assert publish(env, cid).status_code == 502
    assert env.status(cid) == "awaiting_approval"


def test_state_save_failure_after_live_publish_flags_needs_review(env, monkeypatch):
    def fail(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(worker_app.store, "mark_published", fail)
    cid = env.draft()
    assert publish(env, cid).status_code == 500
    assert env.status(cid) == "needs_review"      # never auto-retried: the post is live


def test_rollback_marks_rolled_back_and_second_undo_is_409(env):
    cid = env.draft()
    snap = publish(env, cid).json()["snapshot_id"]
    body = {"snapshot_id": snap, "telegram_user_id": 1001}
    assert env.client.post("/rollback", headers=HDR, json=body).status_code == 200
    assert env.status(cid) == "rolled_back"
    assert env.client.post("/rollback", headers=HDR, json=body).status_code == 409


def test_rollback_requires_authorization_and_failed_undo_releases_claim(env):
    cid = env.draft()
    snap = publish(env, cid).json()["snapshot_id"]
    assert env.client.post("/rollback", headers=HDR, json={"snapshot_id": snap, "telegram_user_id": 1002}).status_code == 403
    FakeAdapter.mode = "undo_fail"
    assert env.client.post("/rollback", headers=HDR, json={"snapshot_id": snap, "telegram_user_id": 1001}).status_code == 502
    FakeAdapter.mode = "ok"   # claim was released, so retry works
    assert env.client.post("/rollback", headers=HDR, json={"snapshot_id": snap, "telegram_user_id": 1001}).status_code == 200


def test_reconcile_flags_stuck_publishing_and_requeues_stuck_drafting(env):
    stuck, drafting, fresh = env.draft("publishing"), env.draft("drafting"), env.draft("publishing")
    env.cur.execute("UPDATE content_calendar SET updated_at = NOW() - interval '2 hours' WHERE calendar_id = ANY(%s::uuid[])", ([stuck, drafting],))
    out = env.client.post("/reconcile", headers=HDR).json()
    assert str(stuck) in out["needs_review"] and str(drafting) in out["requeued"]
    assert env.status(stuck) == "needs_review" and env.status(drafting) == "queued"
    assert env.status(fresh) == "publishing"


def test_reconcile_reports_only_recent_failed_outbox_rows(env):
    old_id = recent_id = None
    try:
        env.cur.execute("DELETE FROM telegram_outbox")
        old_id = env.one(
            "INSERT INTO telegram_outbox (kind, chat_id, payload, status, attempts, last_error, created_at, next_attempt_at) "
            "VALUES ('message', 123, '{}'::jsonb, 'failed', 10, 'HTTP 400', NOW() - interval '2 days', NOW() - interval '2 days') "
            "RETURNING id::text"
        )
        recent_id = env.one(
            "INSERT INTO telegram_outbox (kind, chat_id, payload, status, attempts, last_error, created_at, next_attempt_at) "
            "VALUES ('message', 123, '{}'::jsonb, 'failed', 1, 'HTTP 400', NOW(), NOW()) RETURNING id::text"
        )
        out = env.client.post("/reconcile", headers=HDR).json()
        assert out["telegram_outbox_failed_recent"] == 1
        assert out["outbox_failed_recent"] == 1
    finally:
        env.cur.execute("DELETE FROM telegram_outbox WHERE id = ANY(%s::uuid[])", ([old_id, recent_id],))



def test_reconcile_reports_inbox_and_prunes_done_rows(env):
    ids = []
    try:
        env.cur.execute("DELETE FROM telegram_inbox")
        old_done = env.one(
            "INSERT INTO telegram_inbox (source, update_id, payload, status, attempts, processed_at, created_at, next_attempt_at) "
            "VALUES ('telegram', 991100000500001, '{\"secret\":\"old\"}'::jsonb, 'done', 1, NOW() - interval '8 days', NOW() - interval '8 days', NOW()) RETURNING id::text"
        )
        recent_done = env.one(
            "INSERT INTO telegram_inbox (source, update_id, payload, status, attempts, processed_at, created_at, next_attempt_at) "
            "VALUES ('telegram', 991100000500002, '{\"x\":1}'::jsonb, 'done', 1, NOW() - interval '1 hour', NOW() - interval '1 hour', NOW()) RETURNING id::text"
        )
        failed_recent = env.one(
            "INSERT INTO telegram_inbox (source, update_id, payload, status, attempts, last_error, created_at, next_attempt_at) "
            "VALUES ('telegram', 991100000500003, '{\"x\":2}'::jsonb, 'failed', 5, 'HTTP 400', NOW(), NOW()) RETURNING id::text"
        )
        failed_old = env.one(
            "INSERT INTO telegram_inbox (source, update_id, payload, status, attempts, last_error, created_at, next_attempt_at) "
            "VALUES ('telegram', 991100000500004, '{\"x\":3}'::jsonb, 'failed', 5, 'HTTP 400', NOW() - interval '2 days', NOW() - interval '2 days') RETURNING id::text"
        )
        stale_pending = env.one(
            "INSERT INTO telegram_inbox (source, update_id, payload, status, attempts, created_at, next_attempt_at) "
            "VALUES ('telegram', 991100000500005, '{}'::jsonb, 'pending', 0, NOW() - interval '10 minutes', NOW() - interval '10 minutes') RETURNING id::text"
        )
        future_pending = env.one(
            "INSERT INTO telegram_inbox (source, update_id, payload, status, attempts, created_at, next_attempt_at) "
            "VALUES ('telegram', 991100000500006, '{}'::jsonb, 'pending', 0, NOW(), NOW() + interval '10 minutes') RETURNING id::text"
        )
        ids = [old_done, recent_done, failed_recent, failed_old, stale_pending, future_pending]
        out = env.client.post("/reconcile", headers=HDR).json()
        assert out["telegram_inbox_failed_recent"] == 1
        assert out["telegram_inbox_stale"] == 1
        assert out["pruned_done"] >= 1
        assert env.one("SELECT count(*) FROM telegram_inbox WHERE id = %s", old_done) == 0
        env.cur.execute("SELECT payload FROM telegram_inbox WHERE id = %s", (recent_done,))
        assert env.cur.fetchone()[0] == {}
        env.cur.execute("SELECT count(*) FROM telegram_inbox WHERE id = ANY(%s::uuid[]) AND status = 'failed'", ([failed_recent, failed_old],))
        assert env.cur.fetchone()[0] == 2
    finally:
        if ids:
            env.cur.execute("DELETE FROM telegram_inbox WHERE id = ANY(%s::uuid[])", (ids,))


def test_uncertain_publish_flags_needs_review_and_never_reverts(env):
    FakeAdapter.mode = "uncertain"
    cid = env.draft()
    r = publish(env, cid)
    assert r.status_code == 502 and "needs_review" in r.text
    assert env.status(cid) == "needs_review"      # not awaiting_approval: a retry would hit the slug check


def test_uncertain_update_keeps_the_original_for_a_manual_undo(env):
    FakeAdapter.mode = "uncertain"
    cid = env.draft()
    env.cur.execute("UPDATE content_calendar SET published_external_id = 'wp_posts_9' WHERE calendar_id = %s", (cid,))
    assert publish(env, cid).status_code == 502
    assert env.status(cid) == "needs_review"
    assert env.one("SELECT count(*) FROM pre_edit_snapshot WHERE calendar_id = %s", cid) == 1


def test_draft_failed_status_and_attempt_counter_exist(env):
    cid = env.draft("queued")
    env.cur.execute("UPDATE content_calendar SET status = 'draft_failed', draft_attempts = 3 WHERE calendar_id = %s", (cid,))
    assert env.status(cid) == "draft_failed"


def test_rerunning_migration_004_does_not_reopen_the_vault(env, dbname):
    """The old guide re-ran 004 plus a blanket GRANT, which gave seo_app back site_credentials."""
    env.cur.execute("GRANT ALL ON TABLE site_credentials TO seo_app")        # what the old guide did
    assert env.one("SELECT has_table_privilege('seo_app', 'site_credentials', 'SELECT')") is True
    env.cur.execute((ROOT / "db/migrations/004_status_check_and_approval_audit.sql").read_text())
    for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
        assert env.one("SELECT has_table_privilege('seo_app', 'site_credentials', %s)", priv) is False
    # and the app role still works everywhere else
    assert env.one("SELECT has_table_privilege('seo_app', 'content_calendar', 'UPDATE')") is True


def _wf06_reset(env, cid, transient):
    """Runs WF 06's real 'Reset Stuck Item to Queued' SQL (n8n $1/$2 placeholders -> psycopg2)."""
    import json as _json
    import pathlib
    wf = _json.loads((pathlib.Path(__file__).resolve().parent.parent / "n8n-workflows" / "06_high_volume_blog_pipeline.json").read_text(encoding="utf-8"))
    sql = next(n for n in wf["nodes"] if n["name"] == "Reset Stuck Item to Queued")["parameters"]["query"]
    env.cur.execute(sql.replace("$1", "%(a)s").replace("$2", "%(b)s"), {"a": str(cid), "b": transient})
    return env.cur.fetchone()


def test_wf06_bad_output_gives_up_after_three_attempts(env):
    cid = env.draft("drafting")
    states = [_wf06_reset(env, cid, False)[1] for _ in range(3)]
    assert states == ["queued", "queued", "draft_failed"]


def test_wf06_provider_errors_get_a_larger_but_finite_cap(env):
    cid = env.draft("drafting")
    states = [_wf06_reset(env, cid, True)[1] for _ in range(10)]
    assert states[:9] == ["queued"] * 9 and states[9] == "draft_failed"
    assert env.one("SELECT draft_attempts FROM content_calendar WHERE calendar_id=%s", cid) == 0   # not blamed on the model


def test_wf06_counters_are_independent(env):
    cid = env.draft("drafting")
    for _ in range(9):
        _wf06_reset(env, cid, True)
    assert _wf06_reset(env, cid, False)[1] == "queued"     # 9 provider errors do not eat the bad-output budget


def _bot_ctx(env, role="editor", tg=1001, uid=None):
    conn = psycopg2.connect("")
    conn.autocommit = True
    return conn, CommandContext(
        conn=conn, user={"user_id": str(uid or env.editor), "role": role},
        permitted_sites=[], chat_id=1, telegram_user_id=tg, source="fixture",
        request_id="req-approve-version", update_id=1,
    )


def _bot_text(resp):
    return "\n".join(chunk.text for chunk in resp.reply_chunks)


def test_approve_without_version_is_refused(env):
    cid = env.draft(version=2)
    conn, ctx = _bot_ctx(env)
    try:
        resp = commands.dispatch(ctx, "approve", str(cid))
        cb = commands.callback_action(ctx, "approve", ["approve", str(cid)])
    finally:
        conn.close()
    for out in (resp, cb):
        text = _bot_text(out)
        assert "Draft version is required" in text
        assert "/approve" in text
    assert env.status(cid) == "awaiting_approval"
    assert env.one("SELECT approved_by_user_id FROM content_calendar WHERE calendar_id=%s", cid) is None


def test_approve_with_non_numeric_version_is_refused(env):
    cid = env.draft(version=2)
    conn, ctx = _bot_ctx(env)
    try:
        resp = commands.dispatch(ctx, "approve", f"{cid} not-a-version")
    finally:
        conn.close()
    assert "Invalid draft version" in _bot_text(resp)
    assert env.status(cid) == "awaiting_approval"
    assert env.one("SELECT approved_by_user_id FROM content_calendar WHERE calendar_id=%s", cid) is None


def test_approve_with_stale_version_does_not_publish(env):
    cid = env.draft(version=3)
    conn, ctx = _bot_ctx(env)
    try:
        resp = commands.dispatch(ctx, "approve", f"{cid} v2")
    finally:
        conn.close()
    assert "stale_draft" in _bot_text(resp)
    assert env.status(cid) == "awaiting_approval"
    assert env.one("SELECT approved_by_user_id FROM content_calendar WHERE calendar_id=%s", cid) is None


def test_approve_with_correct_version_publishes(env):
    cid = env.draft(version=2)
    conn, ctx = _bot_ctx(env)
    try:
        resp = commands.dispatch(ctx, "approve", f"{cid} v2")
    finally:
        conn.close()
    assert "published" in _bot_text(resp)
    assert env.status(cid) == "published"
    assert env.one("SELECT approved_by_user_id FROM content_calendar WHERE calendar_id=%s", cid) == env.editor


def test_pending_and_queue_messages_include_draft_version_and_buttons(env):
    cid = env.draft(version=4)
    conn, ctx = _bot_ctx(env)
    try:
        pending = commands.dispatch(ctx, "pending", "")
        queue = commands.dispatch(ctx, "queue", "")
    finally:
        conn.close()
    pending_text = _bot_text(pending)
    assert "version v4" in pending_text
    markup = pending.reply_chunks[-1].reply_markup
    callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
    assert f"approve:{cid}:v4" in callbacks
    assert f"reject:{cid}:v4" in callbacks
    assert "v4" in _bot_text(queue)
