import socket
import pytest
from fastapi.testclient import TestClient

from adapters.shared import extractor_client

TOKEN = "t" * 32


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.1", "::1"])
def test_extractor_blocks_non_public_ips(monkeypatch, ip):
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80))],
    )
    with pytest.raises(ValueError, match="non-public"):
        extractor_client._validate_public_url("http://internal.test/secret")


def test_extractor_requires_its_own_token(monkeypatch):
    monkeypatch.setenv("WORKER_TOKEN", "w" * 32)
    monkeypatch.setenv("EXTRACTOR_TOKEN", TOKEN)
    client = TestClient(extractor_client.app)
    assert client.post("/extract", json={"url": "https://example.com"}).status_code == 401
    # The worker's token must not work here: a compromised extractor/worker must not be a pivot.
    resp = client.post("/extract", json={"url": "https://example.com"}, headers={"Authorization": "Bearer " + "w" * 32})
    assert resp.status_code == 401


def test_extractor_refuses_to_run_without_its_token(monkeypatch):
    monkeypatch.setenv("WORKER_TOKEN", TOKEN)   # a worker token alone is not enough
    monkeypatch.delenv("EXTRACTOR_TOKEN", raising=False)
    resp = TestClient(extractor_client.app).post(
        "/extract", json={"url": "https://example.com"}, headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 503


def test_extractor_connects_to_the_vetted_ip_not_the_hostname(monkeypatch):
    """Resolving once and connecting to that IP closes the DNS-rebinding gap between check and fetch."""
    import httpx
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))])
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, text="<html><body><article><h1>T</h1><p>" + "A real sentence about topics. " * 60
                              + "</p></article></body></html>")
    result = extractor_client.extract_url_clean("https://example.com/post", transport=httpx.MockTransport(handler))
    assert result.word_count > 50   # also proves trafilatura's Document return type is handled
    assert seen, "no request was made"
    assert seen[0].url.host == "93.184.216.34"
    assert seen[0].headers["host"] == "example.com"
    assert seen[0].extensions["sni_hostname"] == "example.com"
