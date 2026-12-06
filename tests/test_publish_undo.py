import httpx
import pytest
from fastapi.testclient import TestClient

from adapters.base import PlatformError, UncertainOutcome
from adapters.wordpress.adapter import WordPressAdapter
from worker import app as worker_app

CREDS = {"app_user": "u", "app_password": "p"}
TOKEN = "t" * 32
CAL_ID = "22222222-2222-2222-2222-222222222222"
SNAP_ID = "33333333-3333-3333-3333-333333333333"


def wp(handler):
    return WordPressAdapter("shop.example", CREDS, transport=httpx.MockTransport(handler))


def test_publish_new_post_and_undo_trashes_it():
    calls = []
    def handler(req):
        calls.append((req.method, req.url.path))
        if req.method == "GET":
            return httpx.Response(200, json=[])
        if req.method == "POST":
            return httpx.Response(201, json={"id": 42, "link": "https://shop.example/new-post"})
        if req.method == "DELETE":
            return httpx.Response(200, json={"deleted": True})
        return httpx.Response(404)

    adapter = wp(handler)
    res = adapter.publish({"title": "New Post", "slug": "new-post", "body_html": "<p>Hi</p>"})
    assert res["external_id"] == "wp_posts_42"
    assert res["action_type"] == "create"

    adapter.undo({"external_id": res["external_id"], "action_type": "create"})
    assert ("DELETE", "/wp-json/wp/v2/posts/42") in calls


def test_publish_refuses_to_overwrite_existing_slug():
    adapter = wp(lambda req: httpx.Response(200, json=[{"id": 99}]))
    with pytest.raises(PlatformError, match="already exists"):
        adapter.publish({"title": "Dup", "slug": "taken", "body_html": "<p>X</p>"})


def test_snapshot_and_undo_restores_prior_content():
    saved = {}
    def handler(req):
        if req.method == "GET":
            return httpx.Response(200, json={
                "id": 7, "link": "https://shop.example/old", "slug": "old",
                "title": {"raw": "Old Title"}, "content": {"raw": "<p>Old</p>"},
            })
        if req.method == "POST":
            saved["body"] = req.read().decode()
            return httpx.Response(200, json={"id": 7})
        return httpx.Response(404)

    adapter = wp(handler)
    snap = adapter.snapshot("wp_posts_7")
    assert snap["prior_title"] == "Old Title"
    adapter.undo(snap)
    assert "Old Title" in saved["body"]


@pytest.mark.parametrize("bad_status", ["rejected", "published", "rolled_back", "drafting"])
def test_publish_rejects_non_awaiting_approval_statuses(monkeypatch, bad_status):
    monkeypatch.setenv("WORKER_TOKEN", TOKEN)
    monkeypatch.setattr(worker_app.store, "claim_for_publish", lambda *a, **k: (None, f"status_invalid:{bad_status}"))
    client = TestClient(worker_app.app)
    resp = client.post("/publish", json={"calendar_id": CAL_ID, "telegram_user_id": 1, "draft_version": 1}, headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 409


def test_rollback_rejects_second_undo(monkeypatch):
    monkeypatch.setenv("WORKER_TOKEN", TOKEN)
    monkeypatch.setattr(worker_app.store, "claim_snapshot_for_rollback", lambda *a, **k: (None, "already_rolled_back"))
    client = TestClient(worker_app.app)
    resp = client.post("/rollback", json={"snapshot_id": SNAP_ID, "telegram_user_id": 1}, headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 409


def test_publish_wraps_transport_errors_as_platform_error():
    def handler(req):
        raise httpx.ConnectTimeout("boom")
    with pytest.raises(PlatformError, match="ConnectTimeout"):
        wp(handler).publish({"title": "T", "slug": "s", "body_html": "<p>x</p>"})


def test_publish_reports_when_seo_meta_was_silently_dropped():
    def handler(req):
        if req.method == "GET":
            return httpx.Response(200, json=[])
        return httpx.Response(201, json={"id": 5, "link": "https://shop.example/p", "meta": {}})
    res = wp(handler).publish({"title": "T", "slug": "s", "body_html": "<p>x</p>",
                               "meta_title": "MT", "meta_description": "MD"})
    assert res["seo_meta_applied"] is False


def test_undo_restores_excerpt():
    sent = {}
    def handler(req):
        sent["body"] = req.read().decode()
        return httpx.Response(200, json={"id": 7})
    wp(handler).undo({"external_id": "wp_posts_7", "action_type": "update", "prior_title": "A",
                      "slug": "a", "prior_body_html": "<p>a</p>", "prior_meta_description": "old excerpt"})
    assert "old excerpt" in sent["body"]



def _create_with(post_response):
    """Adapter whose slug check passes and whose create POST behaves as post_response says."""
    def handler(req):
        if req.method == "GET":
            return httpx.Response(200, json=[])
        return post_response(req)
    return wp(handler)


DRAFT = {"title": "T", "slug": "s", "body_html": "<p>x</p>"}


@pytest.mark.parametrize("exc", [httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("reset"), httpx.ReadError("eof")])
def test_create_transport_error_after_send_is_uncertain(exc):
    def boom(req):
        raise exc
    with pytest.raises(UncertainOutcome):
        _create_with(boom).publish(DRAFT)


@pytest.mark.parametrize("status", [500, 502, 504])
def test_create_5xx_is_uncertain(status):
    with pytest.raises(UncertainOutcome):
        _create_with(lambda r: httpx.Response(status)).publish(DRAFT)


@pytest.mark.parametrize("resp", [httpx.Response(201, text="<html>not json</html>"), httpx.Response(201, json={"no": "id"})])
def test_create_success_with_unreadable_body_is_uncertain(resp):
    with pytest.raises(UncertainOutcome):
        _create_with(lambda r: resp).publish(DRAFT)


def test_create_that_never_reached_the_server_is_a_plain_failure():
    def refuse(req):
        raise httpx.ConnectError("refused")
    with pytest.raises(PlatformError) as err:
        _create_with(refuse).publish(DRAFT)
    assert not isinstance(err.value, UncertainOutcome)   # safe to retry


def test_create_4xx_is_a_plain_failure():
    with pytest.raises(PlatformError) as err:
        _create_with(lambda r: httpx.Response(403)).publish(DRAFT)
    assert not isinstance(err.value, UncertainOutcome)


def test_updating_a_page_keeps_it_a_page():
    def handler(req):
        return httpx.Response(200, json={"id": 5, "link": "https://shop.example/about"})
    res = wp(handler).publish({**DRAFT, "existing_external_id": "wp_pages_5"})
    assert res["external_id"] == "wp_pages_5"   # was reported as wp_posts_5, so undo hit the wrong object
