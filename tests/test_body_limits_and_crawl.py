"""Round-4 regressions: response bodies are bounded, the WordPress adapter only speaks https to real
hostnames, robots.txt is applied per host, and a crawl has a time budget. All offline."""
import http.server
import itertools
import threading
import time
import tracemalloc
import types
import zlib

import pytest

from adapters.base import PlatformError
from adapters.shared import extractor_client as ec
from adapters.shared import openaeo_site_check as oa
from adapters.wordpress.adapter import WordPressAdapter


class Server:
    def __init__(self, routes):
        outer = self
        self.hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits.append(self.path)
                status, headers, body = routes.get(self.path, (404, {}, b""))
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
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
    monkeypatch.setattr(oa, "_peer_ok", lambda ip, port: port in ports)
    monkeypatch.setattr(ec, "_ip_ok", lambda ip, port: port in ports)


@pytest.fixture(scope="module")
def bomb():
    """512 MiB of zeros as gzip: about 0.5 MB on the wire. Real attackers send far more."""
    c = zlib.compressobj(9, zlib.DEFLATED, 31)
    chunk = b"\0" * (1 << 20)
    out = b"".join(c.compress(chunk) for _ in range(512)) + c.flush()
    assert len(out) < 2_000_000
    return out


def peak_mb(fn):
    tracemalloc.start()
    try:
        try:
            result = fn()
        except Exception as exc:       # the call is allowed to refuse; only memory is under test
            result = exc
        return result, tracemalloc.get_traced_memory()[1] / 1e6
    finally:
        tracemalloc.stop()


GZ = {"Content-Encoding": "gzip", "Content-Type": "text/html"}


def test_extractor_refuses_a_gzip_bomb_without_decoding_it_all(servers, monkeypatch, bomb):
    site = servers({"/": (200, GZ, bomb)})
    allow_only(monkeypatch, site.port)
    monkeypatch.setattr(ec.socket, "getaddrinfo", lambda h, p, *a, **k: [(2, 1, 6, "", ("127.0.0.1", p))])
    result, peak = peak_mb(lambda: ec._fetch_public_html(f"http://bomb.test:{site.port}/"))
    assert isinstance(result, ValueError) and "5 MB" in str(result)
    assert peak < 250, f"decoded {peak:.0f} MB before refusing"      # unbounded, this is 1 GB+


def test_checker_bounds_the_decompressed_size(servers, monkeypatch, bomb):
    site = servers({"/": (200, GZ, bomb)})
    allow_only(monkeypatch, site.port)
    result, peak = peak_mb(lambda: oa.fetch(f"http://127.0.0.1:{site.port}/", tries=1))
    status, _, body, _ = result
    assert status == 200 and len(body) <= 5_000_000
    assert peak < 100, f"held {peak:.0f} MB"


# ------------------------------------------------------------------ WordPress adapter

CREDS = {"app_user": "u", "app_password": "p"}


@pytest.mark.parametrize("domain", [
    "http://shop.example", "https://shop.example", "127.0.0.1", "169.254.169.254", "[::1]", "localhost",
    "shop.example:8443", "shop.example/wp", "user@shop.example", "a b.example", "",
])
def test_wordpress_adapter_rejects_anything_but_a_plain_hostname(domain, monkeypatch):
    monkeypatch.delenv("ALLOW_INSECURE_CMS_URLS", raising=False)
    with pytest.raises(PlatformError):
        WordPressAdapter(domain, CREDS)


def test_wordpress_adapter_uses_https_and_normalises_case(monkeypatch):
    monkeypatch.delenv("ALLOW_INSECURE_CMS_URLS", raising=False)
    assert WordPressAdapter("Shop.Example.com", CREDS)._client_args["base_url"] == "https://shop.example.com"


def test_wordpress_dev_override_allows_a_local_http_site(monkeypatch):
    monkeypatch.setenv("ALLOW_INSECURE_CMS_URLS", "1")
    assert WordPressAdapter("http://127.0.0.1:8080", CREDS)._client_args["base_url"] == "http://127.0.0.1:8080"


# ------------------------------------------------------------------ crawl

PAGE = b"<html><head><title>T</title></head><body>%s</body></html>"


def test_crawl_checks_robots_txt_of_the_host_it_is_about_to_fetch(servers, monkeypatch):
    other = servers({"/x": (200, {}, PAGE % b""), "/ok": (200, {}, PAGE % b""),
                     "/robots.txt": (200, {}, b"User-agent: *\nDisallow: /x\n")})
    home = PAGE % (f'<a href="http://127.0.0.1:{other.port}/x">x</a><a href="http://127.0.0.1:{other.port}/ok">ok</a>').encode()
    seed = servers({"/": (200, {}, home), "/robots.txt": (404, {}, b"")})   # seed's robots would allow both
    allow_only(monkeypatch, seed.port, other.port)
    out = ec.crawl_site_clean(f"http://127.0.0.1:{seed.port}/", max_pages=10, max_depth=1,
                              same_domain_only=False, delay=0)
    assert "/x" not in other.hits and "/ok" in other.hits
    assert out.skipped == 1


def test_crawl_stops_at_its_time_budget_and_says_so(servers, monkeypatch):
    chain = {"/": (200, {}, PAGE % b'<a href="/a">a</a><a href="/b">b</a>'), "/a": (200, {}, PAGE % b""),
             "/b": (200, {}, PAGE % b""), "/robots.txt": (404, {}, b"")}
    site = servers(chain)
    allow_only(monkeypatch, site.port)
    ticks = itertools.chain([0.0, 0.0], itertools.repeat(1000.0))   # budget is spent after the first page
    monkeypatch.setattr(ec, "time", types.SimpleNamespace(monotonic=lambda: next(ticks), sleep=time.sleep))
    out = ec.crawl_site_clean(f"http://127.0.0.1:{site.port}/", max_pages=10, max_depth=1, delay=0, max_seconds=90)
    assert out.timed_out is True and out.pages_crawled == 1


def test_crawl_reports_not_timed_out_when_it_finishes(servers, monkeypatch):
    site = servers({"/": (200, {}, PAGE % b""), "/robots.txt": (404, {}, b"")})
    allow_only(monkeypatch, site.port)
    assert ec.crawl_site_clean(f"http://127.0.0.1:{site.port}/", delay=0).timed_out is False
