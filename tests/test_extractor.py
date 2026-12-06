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


def test_extractor_requires_worker_token(monkeypatch):
    monkeypatch.setenv("WORKER_TOKEN", TOKEN)
    client = TestClient(extractor_client.app)
    resp = client.post("/extract", json={"url": "https://example.com"})
    assert resp.status_code == 401
