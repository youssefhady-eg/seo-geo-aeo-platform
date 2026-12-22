#!/usr/bin/env python3
"""Free technical AEO checks for one domain. Standard library only.

Usage: python3 site_check.py example.com [--pricing /pricing] [--out aeo/site-check.json]
"""
import argparse
import codecs
import gzip
import http.client
import ipaddress
import json
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
import zlib
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

# robots.txt tokens to check, and what each one does. "search" ones fetch pages when an engine answers
# (or build the index it answers from), so blocking them is a problem. "grounding" is Google-Extended:
# not a crawler of its own, but it controls whether Gemini apps and Vertex AI grounding may use the site,
# as well as Gemini training, so blocking it can remove the site from Gemini's citations.
ROBOTS_TOKENS = {
    "OAI-SearchBot": "search", "ChatGPT-User": "search", "GPTBot": "training",
    "PerplexityBot": "search", "Perplexity-User": "search",
    "Claude-SearchBot": "search", "Claude-User": "search", "ClaudeBot": "training",
    "Googlebot": "search", "Google-Extended": "grounding", "Bingbot": "search",
    "DuckAssistBot": "search", "MistralAI-User": "search",
    "Meta-ExternalAgent": "training", "Amazonbot": "training", "Applebot-Extended": "training",
}

# User agents used to test whether a CDN or firewall treats AI crawlers differently.
CRAWLER_UAS = {
    "OAI-SearchBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; OAI-SearchBot/1.0; +https://openai.com/searchbot",
    "ChatGPT-User": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; ChatGPT-User/1.0; +https://openai.com/bot",
    "GPTBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; GPTBot/1.1; +https://openai.com/gptbot",
    "PerplexityBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; PerplexityBot/1.0; +https://perplexity.ai/perplexitybot)",
    "Perplexity-User": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; Perplexity-User/1.0; +https://perplexity.ai/perplexity-user)",
    "ClaudeBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; ClaudeBot/1.0; +claudebot@anthropic.com)",
    "Claude-User": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; Claude-User/1.0; +Claude-User@anthropic.com)",
    "Googlebot": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
    "Bingbot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm) Chrome/116.0.1938.76 Safari/537.36",
    "Meta-ExternalAgent": "meta-externalagent/1.1 (+https://developers.facebook.com/docs/sharing/webmasters/crawler)",
    "Amazonbot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; Amazonbot/0.1; +https://developer.amazon.com/support/amazonbot) Chrome/119.0.6045.214 Safari/537.36",
    "DuckAssistBot": "DuckAssistBot/1.2; (+http://duckduckgo.com/duckassistbot.html)",
    "MistralAI-User": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; MistralAI-User/1.0; +https://docs.mistral.ai/robots)",
}

CDN_CAVEAT = ("The CDN test sends each crawler's user agent from your own IP address. Cloudflare and other CDNs "
              "verify real bots by their IP addresses, so this can be wrong both ways: a CDN may block the fake "
              "bot while letting the real one in (common for Googlebot and Bingbot), or let the fake one in "
              "while blocking the real one. Confirm a block in the CDN's bot settings or server logs before fixing it.")

# Crawl sampling: pages buyers and AI care about first, boilerplate pages last.
KEY_PAGE = re.compile(r"/(pricing|plans?|blogs?|articles|resources|learn|docs?|documentation|guides?|compare|comparisons?|vs|alternatives?|"
                      r"products?|features?|solutions?|platform|integrations?|use-cases?|customers?)(/|$|-)|-vs-|-alternatives?(/|$)")
BOILERPLATE = re.compile(r"/(terms|tos|privacy|legal|cookies?|careers|jobs|security|trust|our-team|team|about|about-us|"
                         r"company|imprint|impressum|gdpr|dpa|accessibility|press|brand|contact)(/|$|[-.])")

CTX = ssl.create_default_context()

# --- SSRF guard -------------------------------------------------------------------------------
# This script is run by the worker on behalf of a caller, against a site the caller names. Every
# request it makes (the site, redirects, sitemap entries, subdomains) must stay on public addresses.
# The check is made on the address the socket actually connected to, before any request is sent,
# so redirects and DNS rebinding cannot reach internal services.
INVISIBLE_RE = re.compile(r"[\u00AD\u061C\u200B-\u200F\u202A-\u202E\u2060-\u206F\uFEFF]")
DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?([.][a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")

def strip_invisible(value):
    """Removes Unicode format/BiDi/zero-width characters before domain validation."""
    return INVISIBLE_RE.sub("", str(value or ""))


JS_SHELL_MOUNT_RE = re.compile(r"""\bid\s*=\s*["'](?:root|app|__next|__nuxt)["']|\bdata-reactroot\b""", re.I)
JS_SHELL_MODULE_SCRIPT_RE = re.compile(r"""<script\b[^>]*\btype\s*=\s*["']module["']""", re.I)
JS_SHELL_EXTERNAL_SCRIPT_RE = re.compile(r"""<script\b[^>]*\bsrc\s*=\s*["'][^"']+["']""", re.I)


def detect_js_shell(raw_html, raw_html_text_chars):
    """Pure detection of JavaScript-rendered shell pages.

    Suspicious when the visible raw HTML text is under 200 characters AND the page
    carries an SPA mount node or an external/module script bundle. No network or
    subprocess imports; safe to call from adapters/worker.
    """
    try:
        chars = int(raw_html_text_chars or 0)
    except (TypeError, ValueError):
        chars = 0
    raw = str(raw_html or "")
    reasons = []
    if chars < 200:
        reasons.append(f"raw_html_text_chars={chars} < 200")
    has_mount = bool(JS_SHELL_MOUNT_RE.search(raw))
    if has_mount:
        reasons.append("spa_mount_node")
    has_module = bool(JS_SHELL_MODULE_SCRIPT_RE.search(raw))
    if has_module:
        reasons.append("module_script")
    has_external = bool(JS_SHELL_EXTERNAL_SCRIPT_RE.search(raw))
    if has_external:
        reasons.append("external_script_bundle")
    js_shell = chars < 200 and (has_mount or has_module or has_external)
    return {"js_shell_suspected": js_shell, "reasons": reasons if js_shell else []}
PRICING_RE = re.compile(r"^/(?!/)[A-Za-z0-9._~%/-]*$")   # a path only: no '@', ':', '?', '#' or '\\'


def valid_domain(domain):
    """A bare hostname: no scheme, port, credentials or path (invisible format chars stripped)."""
    domain = strip_invisible(domain)
    return bool(domain) and len(domain) <= 253 and bool(DOMAIN_RE.match(domain))


def valid_pricing_path(path):
    return bool(path) and len(path) <= 200 and bool(PRICING_RE.match(path))


def same_site(url, domain):
    host = (urlparse(url).hostname or "").lower()
    root = domain.removeprefix("www.")
    return host == root or host == "www." + root or host.endswith("." + root)


def _peer_ok(ip, port):
    """True if the script may talk to this address. Tests replace this to use local servers."""
    return ipaddress.ip_address(ip.split("%")[0]).is_global


def _guarded_connect(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
    sock = socket.create_connection(address, timeout, source_address)
    ip, port = sock.getpeername()[:2]
    if not _peer_ok(ip, port):
        sock.close()
        raise urllib.error.URLError(f"refusing to connect to non-public address {ip}")
    return sock


class _GuardedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._create_connection = _guarded_connect


class _GuardedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._create_connection = _guarded_connect   # runs before the TLS handshake


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_GuardedHTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_GuardedHTTPSConnection, req, context=CTX)


def _build_opener():
    # Only http/https, never proxies from the environment, and no file:/ftp:/data: handlers.
    opener = urllib.request.OpenerDirector()
    for h in (urllib.request.ProxyHandler({}), urllib.request.UnknownHandler(), _HTTPHandler(),
              urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPRedirectHandler(),
              urllib.request.HTTPErrorProcessor(), _HTTPSHandler()):
        opener.add_handler(h)
    return opener


OPENER = _build_opener()


def retryable_status(status):
    """Transient responses that should be retried and, if they persist, reported as unverified."""
    return status is None or status == 429 or (isinstance(status, int) and status >= 500)


def fetch(url, ua=BROWSER_UA, limit=5_000_000, tries=3, backoff=0.4):
    """Return (status, headers, text, final_url). status is None when no answer was received.

    Retries transient HTTP 429 / 5xx / transport failures with short backoff. Callers should
    treat a status that is still retryable_status() after all retries as ``unverified``,
    never as ``missing``.
    """
    result = (None, {}, "ERROR: not attempted", url)
    for attempt in range(max(1, tries)):
        result = _fetch_once(url, ua, limit)
        if not retryable_status(result[0]):
            return result
        if attempt < max(1, tries) - 1:
            time.sleep(backoff * (attempt + 1))
    return result


_CONTENT_TYPE_CHARSET_RE = re.compile(r"charset=['\"]?([A-Za-z0-9_.:-]+)", re.I)
_META_CHARSET_RE = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?\s*([A-Za-z0-9_.:-]+)", re.I)


def _header_value(headers, name):
    for k, v in (headers or {}).items():
        if k.lower() == name.lower():
            return v
    return None


def _decode_body(body, headers):
    """Decodes a response body using Content-Type charset, then <meta charset>, fallback utf-8."""
    candidates = []
    ct = _header_value(headers, "Content-Type") or ""
    m = _CONTENT_TYPE_CHARSET_RE.search(ct)
    if m:
        candidates.append(m.group(1))
    mm = _META_CHARSET_RE.search(body[:8192])
    if mm:
        candidates.append(mm.group(1).decode("ascii", "ignore"))
    for name in candidates:
        try:
            codecs.lookup(name)
        except LookupError:
            continue
        try:
            return body.decode(name, "replace")
        except (UnicodeDecodeError, LookupError):
            continue
    return body.decode("utf-8", "replace")


def _fetch_once(url, ua, limit):
    if urlparse(url).scheme not in ("http", "https"):
        return None, {}, "ERROR: only http and https URLs are fetched", url
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*",
                                               "Accept-Encoding": "gzip"})
    try:
        with OPENER.open(req, timeout=20) as r:
            body = r.read(limit)
            if r.headers.get("Content-Encoding") == "gzip" or body[:2] == b"\x1f\x8b":
                try:
                    # decompressobj tolerates a body cut off at the read limit; gzip.decompress doesn't.
                    # max_length bounds the OUTPUT: 'limit' compressed bytes can otherwise expand ~1000x.
                    body = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(body, limit)
                except Exception:
                    pass
            hdrs = dict(r.headers)
            return r.status, hdrs, _decode_body(body, hdrs), r.geturl()
    except urllib.error.HTTPError as e:
        raw = e.read(200_000) if e.fp else b""
        hdrs = dict(e.headers or {})
        return e.code, hdrs, _decode_body(raw, hdrs), url
    except Exception as e:  # network error, TLS, timeout
        return None, {}, f"ERROR: {e}", url


class TextAndMeta(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text, self.skip, self.jsonld, self.canonical, self.robots = [], 0, [], None, ""
        self._in_ld = False
        self._ld_buf = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style", "noscript", "svg", "template"):
            self.skip += 1
            if tag == "script" and (a.get("type") or "").lower() == "application/ld+json":
                self._in_ld, self._ld_buf = True, []
        if tag == "link" and (a.get("rel") or "").lower() == "canonical":
            self.canonical = a.get("href")
        if tag == "meta" and (a.get("name") or "").lower() in ("robots", "googlebot"):
            self.robots += " " + (a.get("content") or "").lower()

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg", "template"):
            self.skip = max(0, self.skip - 1)
            if tag == "script" and self._in_ld:
                self.jsonld.append("".join(self._ld_buf))
                self._in_ld = False

    def handle_data(self, data):
        if self._in_ld:
            self._ld_buf.append(data)
        elif not self.skip:
            self.text.append(data)


def parse_html(html):
    p = TextAndMeta()
    try:
        p.feed(html)
    except Exception:
        pass
    text = re.sub(r"\s+", " ", " ".join(p.text)).strip()
    types = set()
    for blob in p.jsonld:
        try:
            data = json.loads(blob)
        except Exception:
            continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                t = item.get("@type")
                if isinstance(t, list):
                    types.update(map(str, t))
                elif t:
                    types.add(str(t))
                stack.extend(v for v in item.values() if isinstance(v, (dict, list)))
    return text, sorted(types), p.canonical


def page_meta(html):
    p = TextAndMeta()
    try:
        p.feed(html)
    except Exception:
        pass
    text = re.sub(r"\s+", " ", " ".join(p.text)).strip()
    return len(text), p.canonical, p.robots


def norm(url):
    url = (url or "").split("#")[0].split("?")[0].rstrip("/").lower()
    return re.sub(r"^https?://(www\.)?", "", url)


def crawl_order(urls):
    """Key pages (pricing, blog, docs, comparisons, product) first, then other pages, then legal and
    company boilerplate. Within each tier, take one page per top-level section in turn, shortest first,
    so 300 blog posts don't crowd out the product pages."""
    tiers = ([], [], [])
    for u in sorted(urls, key=lambda u: (urlparse(u).path.rstrip("/").count("/"), len(u))):
        path = urlparse(u).path.lower()
        tiers[2 if BOILERPLATE.search(path) else 0 if KEY_PAGE.search(path) else 1].append(u)
    ordered = []
    for tier in tiers:
        sections = {}
        for u in tier:
            sections.setdefault((urlparse(u).path.strip("/").split("/") or [""])[0], []).append(u)
        queues = list(sections.values())
        while queues:
            ordered += [q.pop(0) for q in queues]
            queues = [q for q in queues if q]
    return ordered


def crawl(urls, limit):
    urls = list(dict.fromkeys(urls))
    picked = (urls[:2] + crawl_order(urls[2:]))[:limit]
    rows, problems, unreachable = [], [], []
    for u in picked:
        status, headers, html, final = fetch(u)
        if status is None:
            unreachable.append(f"{u}: {html.removeprefix('ERROR: ')}")
            rows.append({"url": u, "status": None, "error": html})
            continue
        h = {k.lower(): v for k, v in headers.items()}
        chars, canonical, robots = page_meta(html) if status == 200 else (0, None, "")
        noindex = "noindex" in robots or "noindex" in (h.get("x-robots-tag") or "").lower()
        row = {"url": u, "status": status, "text_chars": chars, "canonical": canonical, "noindex": noindex}
        rows.append(row)
        if status != 200:
            problems.append(f"{u} returned {status}.")
            continue
        if noindex:
            problems.append(f"{u} has a noindex tag, so search engines and AI search won't show it.")
        if not canonical:
            problems.append(f"{u} has no canonical tag.")
        elif norm(urljoin(final, canonical)) != norm(final):
            problems.append(f"{u} has a canonical pointing to a different page ({canonical}).")
        if chars < 200:
            problems.append(f"{u} has only {chars} characters of text in its raw HTML (needs JavaScript to show content).")
    return rows, problems, unreachable


def robots_rules(robots_txt):
    """Return {lowercased agent: [(allow?, path), ...]} from a robots.txt."""
    groups, current, last_was_agent = {}, [], False
    for raw in robots_txt.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, val = [s.strip() for s in line.split(":", 1)]
        key = key.lower()
        if key == "user-agent":
            if not last_was_agent:
                current = []
            current.append(val.lower())
            groups.setdefault(val.lower(), [])
            last_was_agent = True
        elif key in ("allow", "disallow"):
            last_was_agent = False
            for agent in current:
                groups[agent].append((key == "allow", val))
        else:
            last_was_agent = False
    return groups


def blocked(groups, token, path="/"):
    rules = groups.get(token.lower())
    if rules is None:
        rules = groups.get("*", [])
    best = None  # longest matching rule wins; Allow wins ties
    for allow, rule_path in rules:
        if rule_path == "":
            continue
        pattern = re.escape(rule_path).replace(r"\*", ".*")
        if pattern.endswith(r"\$"):
            pattern = pattern[:-2] + "$"
        if re.match(pattern, path):
            if best is None or len(rule_path) > len(best[1]) or (len(rule_path) == len(best[1]) and allow):
                best = (allow, rule_path)
    return bool(best and not best[0])


def related_hosts(domain, urls):
    """docs.* and blog.* subdomains of the site seen in the sitemap or homepage links."""
    root = domain.removeprefix("www.")
    found = set()
    for u in urls:
        h = urlparse(u).netloc.lower().split(":")[0]
        if h.startswith(("docs.", "blog.")) and h.endswith("." + root):
            found.add(h)
    return sorted(found)


def check_robots(groups, paths):
    """{token: [blocked paths]} for every token in ROBOTS_TOKENS."""
    return {token: [p for p in paths if blocked(groups, token, p)] for token in ROBOTS_TOKENS}


def robots_problems(where, blocked_paths):
    problems = []
    for token, paths in blocked_paths.items():
        if not paths:
            continue
        kind, shown = ROBOTS_TOKENS[token], ", ".join(paths)
        if kind == "search":
            problems.append(f"{where} robots.txt blocks {token} from {shown}. {token} fetches pages for answers "
                            "(or builds the index answers come from), so that engine can't read those pages.")
        elif kind == "grounding":
            problems.append(f"{where} robots.txt blocks Google-Extended from {shown}. That also stops Gemini apps and "
                            "Vertex AI grounding from using those pages, which can remove the site from Gemini's citations.")
    return problems


CHALLENGE_HEADERS = ("cf-mitigated", "x-datadome", "x-datadome-cid", "x-perimeterx", "x-px-block",
                     "x-sucuri-block", "x-iinfo", "x-amzn-waf-action")
_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_CHALLENGE_TITLE_RE = re.compile(
    r"just a moment|attention required|verify you are human|verify you are a human|checking your browser|"
    r"access denied|ddos-guard|human verification|please wait while|security check|captcha",
    re.I,
)


def _title_of(body):
    m = _TITLE_TAG_RE.search((body or "")[:20000])
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


def challenge_evidence(status, headers, body):
    """Returns 'header' | 'title' | 'status' | None.

    Normal 200 OK pages that merely embed reCAPTCHA scripts are NOT challenges: the body is only
    inspected through its <title> and explicit challenge headers.
    """
    h = {k.lower(): (v or "") for k, v in (headers or {}).items()}
    if any(key in h for key in CHALLENGE_HEADERS):
        return "header"
    if _CHALLENGE_TITLE_RE.search(_title_of(body)):
        return "title"
    if status in (403, 429, 503):
        return "status"
    return None


def looks_challenged(status, headers, body):
    return challenge_evidence(status, headers, body) is not None


def sitemap_info(base, robots_txt):
    urls = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", robots_txt) or [base + "/sitemap.xml"]
    seen, locs, lastmods, children_read, all_locs, errors, found = set(), 0, [], 0, [], [], []
    unverified = False
    queue = list(urls)
    while queue and children_read < 8:
        sm = queue.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        if not same_site(sm, urlparse(base).hostname or ""):
            errors.append(f"{sm}: skipped, the sitemap is on a different site")
            continue
        status, _, body, _ = fetch(sm)
        children_read += 1
        if retryable_status(status):
            unverified = True
            errors.append(f"{sm}: {body.removeprefix('ERROR: ') if status is None else 'HTTP ' + str(status)}")
            continue
        if status != 200:
            continue
        found.append(sm)
        if "<sitemapindex" in body:
            queue.extend(re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", body))
            continue
        entries = re.findall(r"<url>(.*?)</url>", body, re.S)
        locs += len(entries)
        for e in entries:
            m_loc = re.search(r"<loc>\s*([^<\s]+)", e)
            if m_loc:
                all_locs.append(m_loc.group(1))
            m = re.search(r"<lastmod>\s*([^<\s]+)", e)
            if m:
                lastmods.append(m.group(1)[:10])
    return {
        "sitemaps_found": found,
        "fetch_errors": errors,
        "urls_counted": locs,
        "urls_with_lastmod": len(lastmods),
        "newest_lastmod": max(lastmods) if lastmods else None,
        "distinct_lastmod_dates": len(set(lastmods)),
        "unverified": unverified,
        "note": "counted from up to 8 sitemap files" if children_read >= 8 else "",
    }, all_locs


# --- rich SEO extraction (attribute-order independent) --------------------------------------
class SeoExtract(HTMLParser):
    """Extracts core SEO fields from HTML regardless of attribute order or casing."""

    def __init__(self):
        super().__init__()
        self.title = ""
        self.meta_description = ""
        self.canonical = None
        self.robots = ""
        self.h1s = []
        self.hreflangs = []
        self.jsonld_blocks = []
        self._in_title, self._title_buf = False, []
        self._in_h1, self._h1_buf = False, []
        self._in_ld, self._ld_buf = False, []

    def handle_starttag(self, tag, attrs):
        a = {str(k).lower(): (v or "") for k, v in attrs}
        if tag == "title":
            self._in_title, self._title_buf = True, []
        elif tag == "meta":
            name = (a.get("name") or "").strip().lower()
            if name == "description" and not self.meta_description:
                self.meta_description = (a.get("content") or "").strip()
            if name in ("robots", "googlebot"):
                self.robots += " " + (a.get("content") or "").lower()
        elif tag == "link":
            rel = (a.get("rel") or "").lower().split()
            href = a.get("href") or ""
            if "canonical" in rel and href:
                self.canonical = href.strip()
            if "alternate" in rel and a.get("hreflang") and href:
                self.hreflangs.append(a["hreflang"].strip().lower())
        elif tag == "h1":
            self._in_h1, self._h1_buf = True, []
        elif tag == "script" and (a.get("type") or "").strip().lower() == "application/ld+json":
            self._in_ld, self._ld_buf = True, []

    def handle_endtag(self, tag):
        if tag == "title" and self._in_title:
            self.title = re.sub(r"\s+", " ", "".join(self._title_buf)).strip()
            self._in_title = False
        elif tag == "h1" and self._in_h1:
            self.h1s.append(re.sub(r"\s+", " ", "".join(self._h1_buf)).strip())
            self._in_h1 = False
        elif tag == "script" and self._in_ld:
            self.jsonld_blocks.append("".join(self._ld_buf))
            self._in_ld = False

    def handle_data(self, data):
        if self._in_title:
            self._title_buf.append(data)
        elif self._in_h1:
            self._h1_buf.append(data)
        elif self._in_ld:
            self._ld_buf.append(data)


def jsonld_types(blocks):
    types = set()
    for blob in blocks:
        try:
            data = json.loads(blob)
        except Exception:
            continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                t = item.get("@type")
                if isinstance(t, list):
                    types.update(map(str, t))
                elif t:
                    types.add(str(t))
                stack.extend(v for v in item.values() if isinstance(v, (dict, list)))
    return sorted(types)


def extract_page_seo(html):
    p = SeoExtract()
    try:
        p.feed(html or "")
    except Exception:
        pass
    return {
        "title": p.title,
        "meta_description": p.meta_description,
        "canonical": p.canonical,
        "h1": p.h1s[0] if p.h1s else "",
        "h1_count": len(p.h1s),
        "hreflang": sorted(set(p.hreflangs)),
        "noindex": "noindex" in (p.robots or ""),
        "json_ld_types": jsonld_types(p.jsonld_blocks),
    }


# --- llms.txt / llms-full.txt live probes ----------------------------------------------------
def _looks_like_html(text):
    head = (text or "").lstrip()[:64].lower()
    return head.startswith(("<!doctype", "<html", "<head"))


def probe_llms(base_url, filename="llms.txt"):
    """Probes {base}/{filename} on the canonical origin.

    status is the HTTP status, or "unverified" when transient failures persisted through retries.
    present is True only for a non-empty HTTP 200 text body that is not an HTML page.
    """
    url = base_url.rstrip("/") + "/" + filename.lstrip("/")
    status, headers, body, final = fetch(url, limit=500_000)
    info = {"url": url, "final_url": final, "status": status, "present": False,
            "bytes": 0, "lines": 0, "unverified": False}
    if retryable_status(status):
        info["status"] = "unverified"
        info["unverified"] = True
        info["error"] = body.removeprefix("ERROR: ") if status is None else f"HTTP {status}"
        return info
    if status == 200:
        text = body.strip()
        present = bool(text) and not _looks_like_html(text)
        cl = _header_value(headers, "Content-Length")
        size = None
        try:
            size = int(cl) if cl is not None else None
        except (TypeError, ValueError):
            size = None
        info["present"] = present
        info["bytes"] = size if size is not None else len(text.encode("utf-8", "replace"))
        info["lines"] = len(body.splitlines()) if present else 0
    return info


# --- pricing extraction (MENA + major currencies; optional market_json) -----------------------
_CURRENCY_TOKENS = r"(?:USD|EUR|GBP|EGP|SAR|AED|KWD|QAR|جنيه|ريال|درهم|دولار|ج\.م)"
PRICE_RE = re.compile(
    r"(?:[$€£¥]\s?\d[\d,.]*"
    r"|\d[\d,.]*\s?" + _CURRENCY_TOKENS +
    r"|" + _CURRENCY_TOKENS + r"\s?\d[\d,.]*)",
    re.I,
)


def find_prices(text):
    return list(dict.fromkeys(m.group(0).strip() for m in PRICE_RE.finditer(text or "")))[:12]


# --- sample pages (canonical homepage + up to N priority pages) ------------------------------
def _canonical_url(url, canonical_host=None):
    """Local canonical URL helper (keeps this script standalone/stdlib-only)."""
    u = urlparse(url)
    host = (canonical_host or u.hostname or "").lower()
    path = (u.path or "/").rstrip("/") or "/"
    return f"https://{host}{path}"


def _origin_of(url):
    u = urlparse(url)
    if u.scheme in ("http", "https") and u.netloc:
        return f"{u.scheme}://{u.netloc}"
    return url.rstrip("/")


def sample_page_urls(final_url, sitemap_urls, html, limit=5):
    host = urlparse(final_url).hostname or ""
    candidates = []
    if html:
        for href in re.findall(r"""href\s*=\s*["']([^"'#]+)""", html):
            u = urljoin(final_url, href)
            if same_site(u, host):
                candidates.append(u)
    candidates.extend(u for u in sitemap_urls if same_site(u, host))
    ordered = crawl_order(list(dict.fromkeys(candidates)))
    home_norm = norm(final_url)
    return [u for u in ordered if norm(u) != home_norm][:limit]


def inspect_sample_pages(final_url, sitemap_urls, html, limit=5):
    pages = []
    for u in sample_page_urls(final_url, sitemap_urls, html, limit=limit):
        status, headers, page_html, final = fetch(u, limit=1_500_000)
        if retryable_status(status):
            pages.append({"url": u, "status": "unverified"})
            continue
        if status != 200:
            continue
        seo = extract_page_seo(page_html)
        h = {k.lower(): v for k, v in headers.items()}
        seo["noindex"] = bool(seo["noindex"] or "noindex" in (h.get("x-robots-tag") or "").lower())
        pages.append({"url": final, "status": 200, **seo})
    return pages


def check_site(domain, pricing=None, crawl=0, market=None):
    """Runs all AEO/GEO checks for one domain and returns the report dict."""
    market = market or {}
    problems, unverified_probes, unreachable = [], [], []
    domain = strip_invisible(domain)
    domain = re.sub(r"^https?://", "", str(domain)).strip("/").lower()
    if not valid_domain(domain):
        raise ValueError("The domain must be a plain hostname such as example.com (no port, path or credentials).")
    pricing_path = pricing or market.get("pricing_path") or "/pricing"
    explicit_pricing = bool(pricing or market.get("pricing_path"))
    if not valid_pricing_path(pricing_path):
        raise ValueError("pricing_path must be a path that starts with / such as /pricing.")
    base = "https://" + domain
    report = {"domain": domain, "market": market}

    # Homepage as a browser
    status, headers, html, final_url = fetch(base + "/")
    if retryable_status(status):
        unverified_probes.append({"probe": "homepage", "url": base + "/",
                                  "error": html.removeprefix("ERROR: ") if status is None else f"HTTP {status}"})
        report["homepage"] = {"status": "unverified", "final_url": final_url}
        report["problems"] = problems
        report["could_not_fetch"] = unreachable
        report["unverified_probes"] = unverified_probes
        raise RuntimeError(f"Couldn't reach {base}: {html.removeprefix('ERROR: ') if status is None else 'HTTP ' + str(status)}")

    final_origin = _origin_of(final_url)
    final_host = urlparse(final_url).hostname or domain
    requested_host = domain
    report["canonical_origin"] = {
        "requested_url": base + "/",
        "canonical_url": _canonical_url(final_url, canonical_host=final_host),
        "canonical_host": final_host,
        "redirect_hops": 0 if final_host == requested_host else 1,
        "redirected": final_host != requested_host,
        "apex_redirects_to_www": (requested_host == requested_host.removeprefix("www.")
                                  and final_host == "www." + requested_host),
    }

    text, schema_types, canonical = parse_html(html) if status == 200 else ("", [], None)
    home_seo = extract_page_seo(html) if status == 200 else extract_page_seo("")
    report["homepage"] = {"status": status, "final_url": final_url,
                          "raw_html_text_chars": len(text), "schema_types": schema_types,
                          "canonical": canonical, **{k: v for k, v in home_seo.items() if k not in ("canonical",)}}
    js_shell = detect_js_shell(html if status == 200 else "", len(text))
    report["js_shell_suspected"] = js_shell["js_shell_suspected"]
    report["js_shell_reasons"] = js_shell["reasons"]
    if status != 200:
        problems.append(f"Homepage returned {status} to a normal browser request.")
    else:
        if len(text) < 500:
            problems.append(f"Homepage raw HTML has only {len(text)} characters of text. "
                            "AI crawlers that don't run JavaScript see an almost empty page.")
        if not schema_types:
            problems.append("No JSON-LD structured data on the homepage (Organization or another appropriate schema for the site type).")
        if not canonical:
            problems.append("No canonical tag on the homepage.")

    # robots.txt
    r_status, r_headers, robots_txt, _ = fetch(base + "/robots.txt")
    if retryable_status(r_status):
        unverified_probes.append({"probe": "robots_txt", "url": base + "/robots.txt",
                                  "error": robots_txt.removeprefix("ERROR: ") if r_status is None else f"HTTP {r_status}"})
    elif r_status is None:
        unreachable.append(f"{base}/robots.txt: {robots_txt.removeprefix('ERROR: ')}")
    robots_txt = robots_txt if r_status == 200 else ""
    groups = robots_rules(robots_txt)
    key_paths = list(dict.fromkeys(["/", "/blog/", "/docs/", pricing_path]))
    blocked_paths = check_robots(groups, key_paths)
    report["robots_txt"] = {"status": r_status, "paths_checked": key_paths,
                            "blocked_paths": {t: p for t, p in blocked_paths.items() if p}}
    if not retryable_status(r_status):
        problems.extend(robots_problems("The site's", blocked_paths))

    # CDN / firewall: same homepage as AI crawler user agents
    report["crawler_fetch"] = {}
    browser_ok = status == 200
    report["crawler_fetch_caveat"] = CDN_CAVEAT
    for name, ua in CRAWLER_UAS.items():
        c_status, c_headers, c_body, _ = fetch(base + "/", ua=ua)
        if retryable_status(c_status):
            report["crawler_fetch"][name] = {"status": "unverified", "unverified": True, "challenged": False,
                                             "cdn_warning": False,
                                             "error": c_body.removeprefix("ERROR: ") if c_status is None else f"HTTP {c_status}"}
            unverified_probes.append({"probe": f"crawler_fetch:{name}", "url": base + "/",
                                      "error": c_body.removeprefix("ERROR: ") if c_status is None else f"HTTP {c_status}"})
            continue
        ev = challenge_evidence(c_status, c_headers, c_body)
        challenged = ev is not None
        # CDN bot verification is IP-based: a UA-only mismatch is a caveat/warning, not a confirmed block.
        confirmed = ev in ("header", "title") or (c_status in (401, 403, 406) and ev == "status")
        report["crawler_fetch"][name] = {"status": c_status, "challenged": challenged,
                                         "challenge_evidence": ev, "confirmed": confirmed,
                                         "cdn_warning": bool(challenged and not confirmed)}
        if browser_ok and challenged:
            problems.append(f"Homepage loads for a browser but {name} gets status {c_status} or a challenge page. "
                            "The CDN or firewall may be blocking it even if robots.txt allows it (see the CDN caveat).")

    # llms.txt + llms-full.txt on the canonical origin (after redirects)
    report["llms_txt"] = probe_llms(final_origin, "llms.txt")
    report["llms_full_txt"] = probe_llms(final_origin, "llms-full.txt")
    for key in ("llms_txt", "llms_full_txt"):
        if report[key].get("unverified"):
            unverified_probes.append({"probe": key, "url": report[key]["url"], "error": report[key].get("error", "")})
        elif report[key]["status"] == 404:
            pass  # genuinely missing; reported as absence, not a fetch problem

    # Pricing page
    p_status, p_headers, p_html, p_url = fetch(base + pricing_path)
    if retryable_status(p_status):
        unverified_probes.append({"probe": "pricing_page", "url": base + pricing_path,
                                  "error": p_html.removeprefix("ERROR: ") if p_status is None else f"HTTP {p_status}"})
    p_text = parse_html(p_html)[0] if p_status == 200 else ""
    prices = find_prices(p_text) if p_status == 200 else []
    report["pricing_page"] = {"url": p_url, "path": pricing_path, "status": "unverified" if retryable_status(p_status) else p_status,
                              "applicable": bool(explicit_pricing or p_status == 200),
                              "raw_html_text_chars": len(p_text), "prices_in_raw_html": prices}
    if p_status == 200 and not prices:
        problems.append(f"No prices found in the raw HTML of {pricing_path}. If the page shows prices, "
                        "they're in images or JavaScript, so AI can't quote them.")
    elif p_status is None and not retryable_status(p_status):
        unreachable.append(f"{p_url}: {p_html.removeprefix('ERROR: ')}")
    elif isinstance(p_status, int) and p_status not in (200, 429) and p_status < 500 and explicit_pricing:
        problems.append(f"{pricing_path} returned {p_status}. If pricing lives elsewhere, set market_json.pricing_path.")
    elif isinstance(p_status, int) and p_status not in (200, 429) and p_status < 500 and not explicit_pricing:
        report["pricing_page"]["applicable"] = False

    # Sitemap
    report["sitemap"], sitemap_urls = sitemap_info(base, robots_txt)
    sm = report["sitemap"]
    if sm.get("unverified"):
        unverified_probes.append({"probe": "sitemap", "url": base + "/sitemap.xml", "error": "transient fetch failure"})
    else:
        unreachable.extend(sm["fetch_errors"])
    if sm.get("unverified"):
        pass
    elif sm["urls_counted"] == 0 and sm["fetch_errors"] and not sm["sitemaps_found"]:
        pass  # couldn't fetch it; reported under could_not_fetch, not as a site problem
    elif sm["urls_counted"] == 0:
        problems.append("No sitemap found (checked robots.txt and /sitemap.xml).")
    elif sm["urls_with_lastmod"] == 0:
        problems.append("Sitemap has no last-modified dates.")
    elif sm["distinct_lastmod_dates"] == 1 and sm["urls_counted"] > 20:
        problems.append("Every sitemap URL has the same last-modified date, so the dates carry no information.")

    # robots.txt on docs.* and blog.* subdomains linked from the sitemap or homepage
    links = [urljoin(final_url, h) for h in re.findall(r"""href\s*=\s*["']([^"']+)""", html)] if status == 200 else []
    report["subdomain_robots_txt"] = {}
    for sub in related_hosts(domain, sitemap_urls + links):
        s_status, _, s_txt, _ = fetch(f"https://{sub}/robots.txt")
        if retryable_status(s_status):
            unverified_probes.append({"probe": f"robots_txt:{sub}", "url": f"https://{sub}/robots.txt", "error": "transient fetch failure"})
            continue
        if s_status is None:
            unreachable.append(f"https://{sub}/robots.txt: {s_txt.removeprefix('ERROR: ')}")
            continue
        s_blocked = check_robots(robots_rules(s_txt if s_status == 200 else ""), ["/"])
        report["subdomain_robots_txt"][sub] = {"status": s_status,
                                               "blocked_paths": {t: p for t, p in s_blocked.items() if p}}
        problems.extend(robots_problems(sub, s_blocked))

    # Sample pages: canonical homepage + up to 5 high-value pages (JSON-LD types + core SEO meta)
    sampled = inspect_sample_pages(final_url, sitemap_urls, html, limit=5)
    sampled = [p for p in sampled if p.get("status") == 200]
    report["sample_pages_meta"] = {
        "url": final_url,
        "title": home_seo["title"],
        "meta_description": home_seo["meta_description"],
        "canonical": home_seo["canonical"],
        "h1": home_seo["h1"],
        "hreflang": home_seo["hreflang"],
        "noindex": home_seo["noindex"],
        "json_ld_types": sorted(set(home_seo["json_ld_types"]) | {t for p in sampled for t in p.get("json_ld_types", [])}),
        "pages": [{"url": final_url, "status": status, "title": home_seo["title"], "meta_description": home_seo["meta_description"],
                   "canonical": home_seo["canonical"], "h1": home_seo["h1"], "hreflang": home_seo["hreflang"],
                   "noindex": home_seo["noindex"], "json_ld_types": home_seo["json_ld_types"]}] + sampled,
    }
    for p in report["sample_pages_meta"]["pages"]:
        if p.get("status") == "unverified":
            unverified_probes.append({"probe": "sample_page", "url": p.get("url", ""), "error": "transient fetch failure"})

    if crawl:
        on_site = [u for u in sitemap_urls if same_site(u, domain)]
        must = [final_origin + "/", base + pricing_path]
        rows, crawl_problems, crawl_unreachable = crawl(
            must + [u for u in on_site if norm(u) not in {norm(m) for m in must}], crawl)
        report["crawl"] = rows
        problems.extend(crawl_problems)
        unreachable.extend(crawl_unreachable)

    report["problems"] = problems
    report["could_not_fetch"] = unreachable
    report["unverified_probes"] = unverified_probes
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("domain")
    ap.add_argument("--pricing", default=None, help="path of the pricing page (default: market_json.pricing_path or /pricing)")
    ap.add_argument("--crawl", type=int, default=0, help="also check up to N pages from the sitemap")
    ap.add_argument("--market", default=None, help="JSON object with optional pricing_path, currency, locales, country")
    ap.add_argument("--out")
    args = ap.parse_args()

    market = {}
    if args.market:
        try:
            parsed = json.loads(args.market)
            if isinstance(parsed, dict):
                market = parsed
        except ValueError:
            print("--market must be a JSON object")
            return 2
    try:
        report = check_site(args.domain, pricing=args.pricing, crawl=args.crawl, market=market)
    except ValueError as exc:
        print(str(exc))
        return 2
    except RuntimeError as exc:
        print(str(exc))
        return 2

    out = json.dumps(report, indent=2)
    if args.out:
        with open(args.out, "w") as f:
            f.write(out)
    print(out if not args.out else f"Saved {args.out}")
    problems = report.get("problems") or []
    print("\nProblems found:" if problems else "\nNo problems found by the automatic checks.")
    for p in problems:
        print(" -", p)
    print("\nCaveat:", CDN_CAVEAT)
    unverified = report.get("unverified_probes") or []
    if unverified:
        print("\nUnverified probes (transient network/HTTP failures after retries — NOT site problems):")
        for u in unverified:
            print(f" - {u.get('probe')}: {u.get('url')} ({u.get('error')})")
    if report.get("could_not_fetch"):
        print("\nCouldn't fetch these (network errors or timeouts, not site problems; check them with curl or rerun):")
        for u in report["could_not_fetch"]:
            print(" -", u)


if __name__ == "__main__":
    sys.exit(main())
