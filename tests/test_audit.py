import httpx
import pytest
from urllib.parse import urlparse

from adapters.shared import extractor_client as ec
from worker.audit import analyze_html, run_aeo_audit


def test_healthy_page_scores_high():
    body = " ".join(["keyword"] * 300)
    html = f"""
    <html><head>
      <title>Store Home</title>
      <meta name="description" content="Best products">
      <link rel="canonical" href="https://shop.example/">
      <script type="application/ld+json">{{"@type": "Organization", "name": "Shop"}}</script>
    </head><body><h1>Welcome</h1><p>{body}</p></body></html>
    """
    res = analyze_html("https://shop.example", html)
    assert res["aeo_score"] == 100
    assert res["issues"] == []


def test_noindex_and_missing_schema_flagged():
    html = '<html><head><meta name="robots" content="noindex"></head><body><p>Short</p></body></html>'
    res = analyze_html("https://shop.example", html)
    assert res["noindex"] is True
    assert res["aeo_score"] <= 30
    assert any("noindex" in i.lower() for i in res["issues"])


def _fake_public_resolve(url):
    parsed = urlparse(url)
    return parsed.hostname, "93.184.216.34", parsed.port or (443 if parsed.scheme == "https" else 80)


def test_audit_follows_same_host_www_redirect(monkeypatch):
    monkeypatch.setattr(ec, "_resolve_public", _fake_public_resolve)
    body = " ".join(["word"] * 260)
    html = f'<html><head><title>T</title><meta name="description" content="D"><link rel="canonical" href="https://www.shop.example/"><script type="application/ld+json">{{"@type":"Organization"}}</script></head><body><h1>H</h1><p>{body}</p></body></html>'

    def handler(req):
        if req.headers.get("host") == "shop.example":
            return httpx.Response(301, headers={"Location": "https://www.shop.example/"})
        return httpx.Response(200, text=html)

    res = run_aeo_audit("shop.example", transport=httpx.MockTransport(handler))
    assert res["aeo_score"] == 100


def test_audit_refuses_cross_host_redirect(monkeypatch):
    monkeypatch.setattr(ec, "_resolve_public", _fake_public_resolve)

    def handler(req):
        if req.headers.get("host") == "shop.example":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        return httpx.Response(200, text="<html><body>metadata</body></html>")

    with pytest.raises(RuntimeError, match="cross-host"):
        run_aeo_audit("shop.example", transport=httpx.MockTransport(handler))


def test_openaeo_endpoint_auth_and_ssrf(monkeypatch):
    from fastapi.testclient import TestClient
    from worker import app as worker_app

    monkeypatch.setenv("WORKER_TOKEN", "w" * 32)
    client = TestClient(worker_app.app)

    r_unauth = client.post("/audit/openaeo", json={"domain": "example.com"})
    assert r_unauth.status_code == 401

    r_ssrf = client.post(
        "/audit/openaeo",
        json={"domain": "127.0.0.1"},
        headers={"Authorization": "Bearer " + "w" * 32},
    )
    assert r_ssrf.status_code == 422
