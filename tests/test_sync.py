"""WordPress adapter and worker tests against a simulated platform."""
import httpx
import pytest
from fastapi.testclient import TestClient

from adapters.base import NotSupported, PlatformError
from adapters.registry import get_adapter
from adapters.wordpress.adapter import WordPressAdapter
from worker import app as worker_app

CREDS = {"app_user": "u", "app_password": "p"}
SITE = "11111111-1111-1111-1111-111111111111"
TOKEN = "t" * 32


def row(i, title="Hello &amp; welcome", body="<p>English text</p>"):
    return {"id": i, "link": f"https://shop.example/{i}", "slug": str(i),
            "title": {"rendered": title}, "content": {"rendered": body}}


def wordpress(handler):
    return WordPressAdapter("shop.example", CREDS, transport=httpx.MockTransport(handler))


def paged(request):
    page = int(request.url.params["page"])
    if request.url.path.endswith("/posts"):
        return httpx.Response(200, json=[row(page)], headers={"X-WP-TotalPages": "3"})
    return httpx.Response(200, json=[row(9, "من نحن", "<p>مرحبا بكم في المتجر</p>")])


def test_sync_reads_every_page_and_detects_language():
    items = wordpress(paged).sync()
    assert [i.external_id for i in items] == ["wp_posts_1", "wp_posts_2", "wp_posts_3", "wp_pages_9"]
    assert items[0].title == "Hello & welcome"
    assert [i.language for i in items] == ["en", "en", "en", "ar"]


@pytest.mark.parametrize("response", [
    httpx.Response(401), httpx.Response(301, headers={"Location": "https://evil.example"}),
    httpx.Response(200, text="<html>"), httpx.Response(200, json={"code": "x"}),
])
def test_bad_responses_raise(response):
    with pytest.raises(PlatformError):
        wordpress(lambda r: response).sync()


def test_failure_on_a_later_page_returns_nothing():
    def handler(request):
        if request.url.params["page"] == "2":
            return httpx.Response(500)
        return paged(request)
    with pytest.raises(PlatformError):
        wordpress(handler).sync()


def test_unbuilt_actions_say_so():
    adapter = wordpress(paged)
    assert adapter.capabilities.sync
    assert adapter.capabilities.snapshot
    assert adapter.capabilities.publish
    assert adapter.capabilities.undo
    with pytest.raises(NotSupported):
        get_adapter("unbuilt_unknown", "x.example", {})


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("WORKER_TOKEN", TOKEN)
    return TestClient(worker_app.app)


def post(client, token=TOKEN):
    return client.post("/sync", json={"site_id": SITE}, headers={"Authorization": f"Bearer {token}"})


def test_worker_rejects_bad_or_unset_token(client, monkeypatch):
    assert post(client, "wrong").status_code == 401
    monkeypatch.setenv("WORKER_TOKEN", "")
    assert post(client, "").status_code == 503


@pytest.mark.parametrize("site,status", [
    (None, 404),
    ({"domain": "a.example", "platform_adapter": "wordpress", "credentials": None}, 409),
    ({"domain": "a.example", "platform_adapter": "unbuilt_unknown", "credentials": CREDS}, 200),
    ({"domain": "a.example", "platform_adapter": "wordpress", "credentials": {"x": 1}}, 502),
])
def test_worker_errors(client, monkeypatch, site, status):
    monkeypatch.setattr(worker_app.store, "load_site", lambda _: site)
    resp = post(client)
    assert resp.status_code == status
    if site and site.get("platform_adapter") == "unbuilt_unknown":
        assert resp.json()["status"] == "unsupported"
