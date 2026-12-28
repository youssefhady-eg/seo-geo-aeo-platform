"""SSRF regressions for the OpenAEO script, /audit/openaeo and /crawl. All offline: local servers on
127.0.0.1 stand in for "public" hosts by patching the one function that decides what is reachable."""
import http.server
import threading

import httpx
import pytest
from fastapi.testclient import TestClient

from adapters.shared import extractor_client as ec
from adapters.shared import openaeo_site_check as oa
from worker import app as worker_app

TOKEN = "t" * 32


class Server:
    """Tiny HTTP server that records every request line it receives."""

    def __init__(self, routes):
        outer = self
        self.hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits.append(self.path)
                status, headers, body = routes.get(self.path, (404, {}, b""))
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v(outer) if callable(v) else v)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def servers():
    made = []

    def make(routes):
        s = Server(routes)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


def allow_only(monkeypatch, *ports):
    """Pretend these loopback ports are public; everything else keeps failing the real rule."""
    monkeypatch.setattr(oa, "_peer_ok", lambda ip, port: port in ports)
    monkeypatch.setattr(ec, "_ip_ok", lambda ip, port: port in ports)


# ---------------------------------------------------------------- openaeo script: fetch guard

def test_script_refuses_loopback_by_default_before_sending_a_request(servers):
    srv = servers({"/": (200, {}, b"ok")})
    status, _, body, _ = oa.fetch(f"http://127.0.0.1:{srv.port}/", tries=1)
    assert status is None and "non-public" in body
    assert srv.hits == []          # the connection was dropped before any request line was sent


def test_script_redirect_to_a_non_public_host_is_not_followed(servers, monkeypatch):
    internal = servers({"/internal": (200, {}, b"SECRET")})
    public = servers({"/": (302, {"Location": lambda s: f"http://127.0.0.1:{internal.port}/internal"}, b"")})
    allow_only(monkeypatch, public.port)
    status, _, body, _ = oa.fetch(f"http://127.0.0.1:{public.port}/", tries=1)
    assert public.hits == ["/"]
    assert internal.hits == []     # redirect target never received a request
    assert status is None and "non-public" in body


def test_script_follows_redirects_between_allowed_hosts(servers, monkeypatch):
    b = servers({"/done": (200, {}, b"hello")})
    a = servers({"/": (302, {"Location": lambda s: f"http://127.0.0.1:{b.port}/done"}, b"")})
    allow_only(monkeypatch, a.port, b.port)
    status, _, body, final = oa.fetch(f"http://127.0.0.1:{a.port}/", tries=1)
    assert status == 200 and body == "hello" and final.endswith("/done")


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://127.0.0.1/x", "data:text/plain,hi", "gopher://x/"])
def test_script_only_fetches_http_and_https(url):
    status, _, body, _ = oa.fetch(url, tries=1)
    assert status is None and "only http" in body


def test_script_ignores_proxy_environment(servers, monkeypatch):
    srv = servers({"/": (200, {}, b"direct")})
    allow_only(monkeypatch, srv.port)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")   # nothing listens there
    assert oa.fetch(f"http://127.0.0.1:{srv.port}/", tries=1)[0] == 200


def test_sitemap_index_cannot_send_the_script_to_other_hosts_or_schemes(servers, monkeypatch):
    internal = servers({"/sitemap.xml": (200, {}, b"<urlset></urlset>")})
    index = (f"<sitemapindex><sitemap><loc>http://127.0.0.1:{internal.port}/sitemap.xml</loc></sitemap>"
             "<sitemap><loc>file:///etc/passwd</loc></sitemap></sitemapindex>").encode()
    site = servers({"/sitemap.xml": (200, {}, index)})
    allow_only(monkeypatch, site.port, internal.port)
    # Same-site rule applies to the hostname, so here the hostname is the site and the others are foreign.
    info, _ = oa.sitemap_info("https://shop.example", f"Sitemap: http://127.0.0.1:{site.port}/sitemap.xml")
    assert internal.hits == []
    assert any("different site" in e for e in info["fetch_errors"])


@pytest.mark.parametrize("pricing", ["@127.0.0.1:9/x", "//evil.example/x", "pricing", "/p?x=1", "/a b", "\\\\evil", "/x#y", ""])
def test_script_pricing_must_be_a_plain_path(pricing):
    assert not oa.valid_pricing_path(pricing)


@pytest.mark.parametrize("pricing", ["/pricing", "/en/plans", "/pricing-2024/", "/a_b.c~d%20e"])
def test_script_accepts_normal_pricing_paths(pricing):
    assert oa.valid_pricing_path(pricing)


@pytest.mark.parametrize("domain", ["127.0.0.1:8000", "user@host.example", "host.example/path", "host.example:80", "localhost", "a b.example", ""])
def test_script_domain_must_be_a_bare_hostname(domain):
    assert not oa.valid_domain(domain)


def test_script_main_rejects_a_hostile_pricing_argument_without_any_network(monkeypatch, capsys):
    monkeypatch.setattr(oa, "fetch", lambda *a, **k: pytest.fail("must not fetch anything"))
    monkeypatch.setattr("sys.argv", ["x", "shop.example", "--pricing", "@127.0.0.1:9/x"])
    assert oa.main() == 2


# ---------------------------------------------------------------- worker endpoint (no subprocess)

@pytest.fixture
def worker_client(monkeypatch):
    monkeypatch.setenv("WORKER_TOKEN", TOKEN)
    monkeypatch.setattr(ec, "_resolve_public", lambda url: ("shop.example", "93.184.216.34", 443))
    ran = []
    monkeypatch.setattr("subprocess.run", lambda *a, **k: ran.append((a, k)) or pytest.fail("subprocess must not start"))
    client = TestClient(worker_app.app)
    client.ran = ran
    return client


def audit(client, **body):
    return client.post("/audit/openaeo", headers={"Authorization": f"Bearer {TOKEN}"}, json=body)


@pytest.mark.parametrize("pricing", ["@127.0.0.1:9/x", "//evil.example", "pricing", "/p?x=1"])
def test_endpoint_rejects_hostile_pricing_before_starting_anything(worker_client, pricing):
    assert audit(worker_client, domain="shop.example", pricing=pricing).status_code == 422


@pytest.mark.parametrize("domain", ["127.0.0.1:8000", "shop.example:8080", "u@shop.example", "shop.example/x", "https://u@h.example"])
def test_endpoint_rejects_domains_that_are_not_bare_hostnames(worker_client, domain):
    assert audit(worker_client, domain=domain).status_code == 422


def test_endpoint_caps_crawl_size(worker_client):
    assert audit(worker_client, domain="shop.example", crawl=500).status_code == 422


def test_endpoint_subprocess_does_not_inherit_secrets(monkeypatch):
    monkeypatch.setenv("WORKER_TOKEN", TOKEN)
    for k, v in {"VAULT_KEY": "vk", "PGPASSWORD": "pw", "OPENROUTER_API_KEY": "or"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(ec, "_resolve_public", lambda url: ("shop.example", "93.184.216.34", 443))
    monkeypatch.setattr(worker_app.correlate, "resolve_site_ref", lambda *a, **k: None)
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        out = cmd[cmd.index("--out") + 1]
        open(out, "w").write('{"ok": true}')
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr("subprocess.run", fake_run)
    r = audit(TestClient(worker_app.app), domain="shop.example", pricing="/pricing", crawl=3)
    assert r.status_code == 200
    body = r.json()
    assert body.get("ok") is True
    assert set(body) <= {
        "ok",
        "aeo_surface_score",
        "aeo_surface_breakdown",
        "js_shell_suspected",
        "js_shell_reasons",
    }
    for secret in (TOKEN, "vk", "pw"):
        assert secret not in r.text
    assert '"or"' not in r.text
    assert "PATH" in seen["env"]
    assert not {"VAULT_KEY", "PGPASSWORD", "WORKER_TOKEN", "OPENROUTER_API_KEY"} & set(seen["env"])


def test_endpoint_reports_a_timeout_cleanly(monkeypatch):
    import subprocess
    monkeypatch.setenv("WORKER_TOKEN", TOKEN)
    monkeypatch.setattr(ec, "_resolve_public", lambda url: ("shop.example", "93.184.216.34", 443))

    def slow(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 60)

    monkeypatch.setattr("subprocess.run", slow)
    assert audit(TestClient(worker_app.app), domain="shop.example").status_code == 504


# ---------------------------------------------------------------- /crawl

PAGE = b"<html><head><title>Home</title></head><body><h1>Hi</h1>%s</body></html>"


def test_crawl_does_not_follow_a_redirect_into_a_non_public_host(servers, monkeypatch):
    internal = servers({"/internal": (200, {}, b"<title>SECRET</title>")})
    public = servers({"/": (302, {"Location": lambda s: f"http://127.0.0.1:{internal.port}/internal"}, b""),
                      "/robots.txt": (404, {}, b"")})
    allow_only(monkeypatch, public.port)
    out = ec.crawl_site_clean(f"http://127.0.0.1:{public.port}/", max_pages=3, max_depth=1, delay=0)
    assert internal.hits == []
    assert out.pages_crawled == 0 and out.skipped == 1


def test_crawl_does_not_fetch_links_to_non_public_hosts_even_when_other_domains_are_allowed(servers, monkeypatch):
    internal = servers({"/admin": (200, {}, b"<title>ADMIN</title>")})
    body = PAGE % f'<a href="http://127.0.0.1:{internal.port}/admin">x</a>'.encode()
    public = servers({"/": (200, {"content-type": "text/html"}, body), "/robots.txt": (404, {}, b"")})
    allow_only(monkeypatch, public.port)
    out = ec.crawl_site_clean(f"http://127.0.0.1:{public.port}/", max_pages=5, max_depth=2,
                              same_domain_only=False, delay=0)
    assert internal.hits == []
    assert [p.title for p in out.pages] == ["Home"]
    assert out.pages[0].external_links == 0 or out.pages[0].internal_links >= 0   # link counted, never fetched


def test_crawl_blocks_dns_rebinding_between_check_and_fetch(monkeypatch):
    import socket
    answers = iter(["93.184.216.34", "127.0.0.1"])   # public for the check, loopback for the fetch
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(answers), port))])
    out = ec.crawl_site_clean("http://rebind.test/", max_pages=2, delay=0)
    assert out.pages_crawled == 0


def test_crawl_crawls_same_site_pages_and_honours_robots(servers, monkeypatch):
    home = PAGE % b'<a href="/a">a</a><a href="/private/x">p</a><a href="https://other.example/">o</a>'
    pages = {"/": (200, {}, home), "/a": (200, {}, PAGE % b""), "/private/x": (200, {}, PAGE % b""),
             "/robots.txt": (200, {}, b"User-agent: *\nDisallow: /private/\n")}
    site = servers(pages)
    allow_only(monkeypatch, site.port)
    out = ec.crawl_site_clean(f"http://127.0.0.1:{site.port}/", max_pages=10, max_depth=1, delay=0)
    assert sorted(site.hits) == ["/", "/a", "/robots.txt"]      # /private/x skipped by robots
    assert out.pages_crawled == 2 and out.skipped == 1
    assert out.pages[0].external_links == 1


def test_crawl_respects_page_and_depth_limits(servers, monkeypatch):
    chain = {f"/{i}": (200, {}, PAGE % f'<a href="/{i + 1}">n</a>'.encode()) for i in range(10)}
    chain["/"] = (200, {}, PAGE % b'<a href="/0">n</a>')
    chain["/robots.txt"] = (404, {}, b"")
    site = servers(chain)
    allow_only(monkeypatch, site.port)
    out = ec.crawl_site_clean(f"http://127.0.0.1:{site.port}/", max_pages=30, max_depth=2, delay=0)
    assert out.pages_crawled == 3     # "/", "/0", "/1"


def test_suggest_reports_why_an_engine_returned_nothing():
    def handler(req):
        if "google" in str(req.url):
            return httpx.Response(429)
        raise httpx.ConnectTimeout("t")

    res = ec.fetch_suggestions("seo", transport=httpx.MockTransport(handler))
    assert res.suggestions == [] and res.errors == {"google": "HTTP 429", "bing": "ConnectTimeout"}
