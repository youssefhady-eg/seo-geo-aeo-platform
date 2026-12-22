"""SSRF-safe HTTP fetching shared by worker components.

Every hop (initial URL and each redirect) is validated through
``adapters.shared.extractor_client._resolve_public`` (global/public IPs only: RFC1918,
loopback, link-local, metadata 169.254.169.254, IPv6 ULA/loopback and non-http(s) schemes
are rejected). The connection is made to the vetted IP while the original ``Host`` header
and TLS ``sni_hostname`` extension are preserved, so virtual hosting and certificate
hostname verification keep working for CDN/Vercel/Cloudflare hosts.
"""
from __future__ import annotations

import socket
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from adapters.shared import extractor_client
from worker.urls import apex_domain, canonical_url, normalize_domain

USER_AGENT = "Mozilla/5.0 (compatible; SEOSiteBrainBot/1.0)"
MAX_REDIRECTS = 5
MAX_BYTES = 5 * 1024 * 1024
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)


class SafeHTTPError(Exception):
    """Network/fetch failure in the safe HTTP layer."""


class UnsafeURLError(SafeHTTPError):
    """URL rejected by SSRF validation (non-public IP, bad scheme, unresolved host)."""


@dataclass
class SafeResponse:
    status_code: int
    headers: httpx.Headers
    content: bytes
    url: str
    redirect_hops: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)

    @property
    def text(self) -> str:
        encoding = None
        content_type = self.headers.get("content-type", "")
        for part in content_type.split(";")[1:]:
            key, _, value = part.strip().partition("=")
            if key.lower() == "charset" and value:
                encoding = value.strip().strip('"')
        try:
            return self.content.decode(encoding or "utf-8", errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        import json as _json

        return _json.loads(self.text)


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def _resolve(url: str, allow_private: bool) -> tuple[str, str, int]:
    """Returns (hostname, vetted_ip, port). Raises UnsafeURLError for rejected targets."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise UnsafeURLError("Only http/https URLs with a hostname are allowed")
    if not allow_private:
        try:
            return extractor_client._resolve_public(url)
        except ValueError as exc:
            raise UnsafeURLError(str(exc)) from exc
    host = str(parsed.hostname)
    port = int(parsed.port or _default_port(parsed.scheme))
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise SafeHTTPError(f"Could not resolve host: {host}") from exc
    if not infos:
        raise SafeHTTPError(f"No IP addresses resolved for {host}")
    return host, str(infos[0][4][0]), port


class SafeSession:
    """Reusable httpx client that validates every hop and pins the vetted IP.

    ``allow_private`` is only for explicitly configured internal services (e.g. SearXNG);
    never expose it to user-supplied targets.
    """

    def __init__(
        self,
        *,
        timeout: float = 20.0,
        headers: dict[str, str] | None = None,
        max_redirects: int = MAX_REDIRECTS,
        max_bytes: int = MAX_BYTES,
        allow_private: bool = False,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.timeout = timeout
        self.max_redirects = max_redirects
        self.max_bytes = max_bytes
        self.allow_private = allow_private
        self._headers = {"User-Agent": USER_AGENT}
        if headers:
            self._headers.update(headers)
        self._client = httpx.Client(timeout=timeout, follow_redirects=False, transport=transport)
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._client.close()
            self._closed = True

    def __enter__(self) -> "SafeSession":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def _request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
        follow_redirects: bool = True,
        max_bytes: int | None = None,
        allow_private: bool | None = None,
    ) -> SafeResponse:
        verb = str(method or "GET").upper()
        private = self.allow_private if allow_private is None else allow_private
        limit = max_bytes if max_bytes is not None else self.max_bytes
        per_request_timeout = timeout if timeout is not None else self.timeout
        request_headers = dict(self._headers)
        if headers:
            request_headers.update(headers)

        current = str(httpx.URL(url).copy_with(params=params)) if params else str(url)
        history: list[dict[str, Any]] = []

        for _ in range(self.max_redirects + 1):
            parsed = urlparse(current)
            host, ip, port = _resolve(current, private)
            default_port = _default_port(parsed.scheme)
            host_header = host if port == default_port else f"{host}:{port}"
            target = httpx.URL(current).copy_with(host=ip)
            try:
                with self._client.stream(
                    verb,
                    target,
                    headers={**request_headers, "Host": host_header},
                    extensions={"sni_hostname": host},
                    timeout=per_request_timeout,
                ) as resp:
                    if resp.status_code in _REDIRECT_STATUSES and follow_redirects:
                        location = resp.headers.get("location")
                        if not location:
                            raise SafeHTTPError(f"Redirect HTTP {resp.status_code} without Location")
                        next_url = urljoin(current, location)
                        history.append({"from": current, "to": next_url, "status": resp.status_code})
                        current = next_url
                        continue
                    if verb == "HEAD":
                        return SafeResponse(
                            status_code=resp.status_code,
                            headers=resp.headers,
                            content=b"",
                            url=current,
                            redirect_hops=len(history),
                            history=history,
                        )
                    declared = resp.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > limit and "content-encoding" not in resp.headers:
                        raise SafeHTTPError("Response exceeds size limit")
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in resp.iter_bytes():
                        total += len(chunk)
                        if total > limit:
                            raise SafeHTTPError("Response exceeds size limit")
                        chunks.append(chunk)
                    return SafeResponse(
                        status_code=resp.status_code,
                        headers=resp.headers,
                        content=b"".join(chunks),
                        url=current,
                        redirect_hops=len(history),
                        history=history,
                    )
            except httpx.HTTPError as exc:
                raise SafeHTTPError(f"{type(exc).__name__}: {exc}") from exc
        raise SafeHTTPError("Too many redirects")

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
        follow_redirects: bool = True,
        max_bytes: int | None = None,
        allow_private: bool | None = None,
    ) -> SafeResponse:
        return self._request(
            "GET",
            url,
            headers=headers,
            params=params,
            timeout=timeout,
            follow_redirects=follow_redirects,
            max_bytes=max_bytes,
            allow_private=allow_private,
        )

    def head(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
        follow_redirects: bool = True,
        allow_private: bool | None = None,
    ) -> SafeResponse:
        return self._request(
            "HEAD",
            url,
            headers=headers,
            params=params,
            timeout=timeout,
            follow_redirects=follow_redirects,
            allow_private=allow_private,
        )


def safe_get(url: str, **kwargs: Any) -> SafeResponse:
    """One-shot SSRF-safe GET (use SafeSession when fetching many URLs on one host)."""
    session_keys = {k: kwargs.pop(k) for k in ("timeout", "headers", "max_redirects", "max_bytes", "allow_private", "transport") if k in kwargs}
    headers = kwargs.pop("headers", None)
    with SafeSession(**session_keys) as session:
        return session.get(url, headers=headers, **kwargs)


def resolve_canonical_origin(
    domain: str,
    *,
    timeout: float = 20.0,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Follows redirects from ``https://<domain>/`` and reports the canonical origin.

    Returns ``{requested_url, canonical_url, canonical_host, redirect_hops,
    apex_redirects_to_www, status_code, history}``.
    """
    host_in = normalize_domain(domain, strip_www=False)
    if not host_in:
        raise UnsafeURLError("Empty domain")
    requested = f"https://{host_in}/"
    with SafeSession(timeout=timeout, transport=transport) as session:
        resp = session.get(requested, follow_redirects=True)
    final_host = normalize_domain(resp.url, strip_www=False) or host_in
    apex = apex_domain(host_in)
    return {
        "requested_url": requested,
        "canonical_url": canonical_url(resp.url, canonical_host=final_host),
        "canonical_host": final_host,
        "redirect_hops": resp.redirect_hops,
        "apex_redirects_to_www": (host_in == apex and final_host == f"www.{apex}"),
        "status_code": resp.status_code,
        "history": resp.history,
    }
