"""Catalog connectors. Only public APIs, relays and feeds; no HTML scraping."""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import time
from urllib.parse import quote, urlencode, urljoin, urlsplit
import urllib.request
import xml.etree.ElementTree as ET

import magnet as mg
import verify

PIRATEFACE = "https://pirateface.co"
HF = "https://huggingface.co"
ARCHIVE = "https://archive.org"
ACADEMIC = "https://academictorrents.com"
RELAY = "wss://relay.nostrface.co"
USER_AGENT = "RockoTorrent/0.1"
COOLDOWN = 1.0
DAY = 86400
ALLOWED_LOCALHOST_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_LOCALHOST_PORTS = frozenset({9696, 9117, 5075})  # Prowlarr, Jackett, NZBHydra2
BLOCKED_LOCALHOST_PORTS = frozenset({10190})  # Agent Rocko local daemon/API port
_CREDENTIAL_QUERY_RE = re.compile(r"(?:^|&)(?:api_?key|access_token)=", re.I)


class FetchError(RuntimeError):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def url_origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _blocked_localhost_ports() -> set[int]:
    blocked = set(BLOCKED_LOCALHOST_PORTS)
    for env_name in ("AR_PORT", "ROCKO_PORT", "AGENT_ROCKO_PORT"):
        raw = (os.environ.get(env_name) or "").strip()
        if raw.isdigit():
            blocked.add(int(raw))
    return blocked


def is_allowed_localhost_target(host: str, port: int) -> bool:
    """Allow loopback feeds only on explicitly permitted local indexer hosts/ports."""
    clean_host = (host or "").strip().strip("[]").lower()
    if clean_host not in ALLOWED_LOCALHOST_HOSTS:
        return False
    if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
        return False
    blocked = _blocked_localhost_ports()
    if port in blocked:
        return False
    allowed_pairs: set[tuple[str, int]] = set()
    raw_allowlist = (os.environ.get("ROCKO_TORRENT_LOCALHOST_ALLOWLIST") or "").strip()
    if raw_allowlist:
        for item in raw_allowlist.split(","):
            entry = item.strip()
            if not entry:
                continue
            if entry.startswith("[") and "]:" in entry:
                h_part, p_part = entry[1:].split("]:", 1)
            elif ":" in entry:
                h_part, p_part = entry.rsplit(":", 1)
            else:
                continue
            h_clean = h_part.strip().lower()
            if h_clean in ALLOWED_LOCALHOST_HOSTS and p_part.strip().isdigit():
                p_val = int(p_part.strip())
                if 1024 <= p_val <= 65535 and p_val not in blocked:
                    allowed_pairs.add((h_clean, p_val))
        if (clean_host, port) in allowed_pairs:
            return True
    allowed_ports = set(DEFAULT_LOCALHOST_PORTS) - blocked
    raw_ports = (os.environ.get("ROCKO_TORRENT_LOCALHOST_PORTS") or "").strip()
    if raw_ports:
        for token in raw_ports.split(","):
            tok = token.strip()
            if tok.isdigit():
                p_val = int(tok)
                if 1024 <= p_val <= 65535 and p_val not in blocked:
                    allowed_ports.add(p_val)
    return port in allowed_ports


def _address(host: str, port: int, allow_localhost: bool) -> str:
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise FetchError(f"cannot resolve host {host}") from None
    for entry in found:
        ip = ipaddress.ip_address(entry[4][0].split("%")[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if ip.is_multicast:
            raise FetchError(f"refusing multicast address for {host}")
        if isinstance(ip, ipaddress.IPv6Address) and (
            ip in ipaddress.IPv6Network("64:ff9b::/96") or ip in ipaddress.IPv6Network("64:ff9b:1::/48")
        ):
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            if not embedded.is_global:
                raise FetchError(f"refusing NAT64 private address for {host}")
        if not ip.is_global and not (
            allow_localhost and ip.is_loopback and is_allowed_localhost_target(host, port)
        ):
            raise FetchError(f"refusing private or local address for {host}")
    return found[0][4][0]


def _handlers(
    allow_localhost: bool,
    initial_origin: tuple[str, str, int] | None = None,
    has_credentials: bool = False,
):
    """Connect only to an address that was just checked; restrict schemes and redirect hops."""

    def _hop_allows_local(host: str, port: int) -> bool:
        if not allow_localhost or not is_allowed_localhost_target(host, port):
            return False
        if initial_origin is None:
            return True
        return (host.lower(), port) == (initial_origin[1].lower(), initial_origin[2])

    class Plain(http.client.HTTPConnection):
        def connect(self):
            ip = _address(self.host, self.port, _hop_allows_local(self.host, self.port))
            self.sock = socket.create_connection((ip, self.port), self.timeout)

    class Secure(http.client.HTTPSConnection):
        def connect(self):
            ip = _address(self.host, self.port, _hop_allows_local(self.host, self.port))
            raw = socket.create_connection((ip, self.port), self.timeout)
            self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)

    class H(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(Plain, req)

    class S(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(Secure, req)

    class SafeRedirect(urllib.request.HTTPRedirectHandler):
        max_redirections = 5

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            resolved = urljoin(req.full_url, newurl)
            cur = urlsplit(req.full_url)
            try:
                nxt = urlsplit(resolved)
                nxt_port = nxt.port or (443 if nxt.scheme.lower() == "https" else 80)
            except ValueError:
                raise FetchError("redirect to invalid URL refused") from None
            if nxt.scheme.lower() not in ("http", "https") or not nxt.hostname or nxt.username or nxt.password:
                raise FetchError("redirect to unsupported URL scheme refused")
            if cur.scheme.lower() == "https" and nxt.scheme.lower() != "https":
                raise FetchError("HTTPS downgrade redirect refused")
            cur_origin = url_origin(req.full_url)
            nxt_origin = (nxt.scheme.lower(), nxt.hostname.lower(), nxt_port)
            if has_credentials and (
                nxt_origin != cur_origin
                or (initial_origin is not None and nxt_origin != initial_origin)
            ):
                raise FetchError("cross-origin redirect refused for credentialed request")
            _address(nxt.hostname, nxt_port, _hop_allows_local(nxt.hostname, nxt_port))
            return super().redirect_request(req, fp, code, msg, headers, resolved)

        def http_error_302(self, req, fp, code, msg, headers):
            try:
                fp.close()
            except Exception:
                pass
            return super().http_error_302(req, fp, code, msg, headers)

        http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    opener = urllib.request.OpenerDirector()
    for handler in (H(), S(), urllib.request.ProxyHandler({}), SafeRedirect(), urllib.request.HTTPDefaultErrorHandler()):
        opener.add_handler(handler)
    return opener


def _cooldown(cache_dir: Path | None, host: str) -> None:
    if cache_dir is None:
        time.sleep(COOLDOWN)
        return
    stamp = cache_dir / ("rate-" + re.sub(r"[^A-Za-z0-9.-]", "_", host))
    try:
        wait = COOLDOWN - (time.time() - stamp.stat().st_mtime)
        if wait > 0:
            time.sleep(min(wait, COOLDOWN))
    except OSError:
        pass
    cache_dir.mkdir(parents=True, exist_ok=True)
    stamp.touch()


def http_get(url: str, *, max_bytes: int = 4 << 20, timeout: float = 15,
             allow_localhost: bool = False, cache_dir: Path | None = None,
             has_credentials: bool = False) -> bytes:
    try:
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError:
        raise FetchError("only plain http(s) URLs are allowed") from None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise FetchError("only plain http(s) URLs are allowed")
    _cooldown(cache_dir, parts.hostname)
    origin = (parts.scheme.lower(), parts.hostname.lower(), port)
    credentialed = bool(has_credentials) or bool(_CREDENTIAL_QUERY_RE.search(parts.query))
    opener = _handlers(allow_localhost, initial_origin=origin, has_credentials=credentialed)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    deadline = time.monotonic() + max(timeout * 6, 60)
    try:
        with opener.open(request, timeout=timeout) as response:
            chunks, size = [], 0
            while chunk := response.read(65536):
                size += len(chunk)
                if size > max_bytes or time.monotonic() > deadline:
                    raise FetchError("response too large or too slow")
                chunks.append(chunk)
    except urllib.error.HTTPError as exc:
        raise FetchError(f"{parts.hostname} returned HTTP {exc.code}", exc.code) from None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        # Never echo the URL: it may carry an API key.
        raise FetchError(f"{parts.hostname}: {type(exc).__name__}") from None
    return b"".join(chunks)


def prune_stale_temp_files(cache_dir: Path, max_age_seconds: int = DAY) -> int:
    """Remove stale .tmp staging and rate-stamp files older than max_age_seconds (default 24h)."""
    removed = 0
    try:
        if not cache_dir.is_dir():
            return 0
        cutoff = time.time() - max(0, max_age_seconds)
        with os.scandir(cache_dir) as it:
            for entry in it:
                name = entry.name
                if not (name.endswith(".tmp") or name.startswith("rate-")):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if entry.is_symlink():
                    continue
                if st.st_mtime < cutoff:
                    try:
                        Path(entry.path).unlink(missing_ok=True)
                        removed += 1
                    except OSError:
                        continue
    except OSError:
        pass
    return removed


class Ctx:
    """Cache location and TTL for one tool call."""

    def __init__(self, cache_dir: Path, ttl: int = 3600, use_cache: bool = True, writable: bool = True):
        self.cache_dir, self.ttl, self.use_cache, self.writable = Path(cache_dir), ttl, use_cache, writable
        self.cached = False

    def get(self, url: str, *, ttl: int | None = None, **kwargs) -> bytes:
        path = self.cache_dir / (hashlib.sha256(url.encode()).hexdigest() + ".bin")
        ttl = self.ttl if ttl is None else ttl
        if self.use_cache and path.is_file() and not path.is_symlink() and time.time() - path.stat().st_mtime < ttl:
            self.cached = True
            with open(path, "rb") as handle:
                data = handle.read()
                verify.release_file_cache(handle)
            return data
        data = http_get(url, cache_dir=self.cache_dir if self.writable else None, **kwargs)
        if self.writable:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(f".{os.getpid()}.tmp")
            try:
                with open(temp, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    verify.release_file_cache(handle)
                temp.replace(path)
            except BaseException:
                temp.unlink(missing_ok=True)
                raise
            self._prune_cache(ttl)
        return data

    def _prune_cache(self, ttl: int) -> None:
        prune_stale_temp_files(self.cache_dir, DAY)
        try:
            cutoff = time.time() - max(ttl * 2, 3600)
            bins = sorted(self.cache_dir.glob("*.bin"), key=lambda p: p.stat().st_mtime)
            for old in bins:
                if old.stat().st_mtime < cutoff:
                    old.unlink(missing_ok=True)
            if len(bins) > 200:
                for extra in bins[:-200]:
                    extra.unlink(missing_ok=True)
        except OSError:
            pass

    def json(self, url: str, **kwargs):
        try:
            return json.loads(self.get(url, **kwargs))
        except ValueError:
            raise FetchError(f"{urlsplit(url).hostname}: invalid JSON") from None


def _int(value) -> int:
    try:
        return max(0, min(int(float(value)), 2**53))
    except (TypeError, ValueError, OverflowError):
        return 0


def _result(source: str, title: str, **fields) -> dict:
    clean_title = mg.sanitize_text(title, max_len=200)
    out = {"source": source, "title": clean_title, "repo_id": "", "infohash": "", "magnet": "",
           "torrent_url": "", "size_bytes": 0, "seeders": 0, "leechers": 0, "category": "files",
           "summary": "", "has_sha256": False, "quants": [], "cached": False}
    out.update(fields)
    out["title"] = mg.sanitize_text(out.get("title", ""), max_len=200)
    out["summary"] = mg.sanitize_text(out.get("summary", ""), max_len=240)
    out["repo_id"] = mg.sanitize_text(out.get("repo_id", ""), max_len=200)
    out["quants"] = [
        q for q in (mg.sanitize_text(x, max_len=40) for x in (out.get("quants") or [])) if q
    ]
    if out["magnet"]:
        try:
            parsed_mag = mg.parse_magnet(out["magnet"])
            out["magnet"] = parsed_mag["magnet"]
            if not out["infohash"]:
                out["infohash"] = parsed_mag["infohash"]
        except mg.SourceError:
            out["magnet"] = ""
    key = out["infohash"] or out["torrent_url"] or out["title"]
    out["id"] = f"{source}:" + hashlib.sha256(key.encode()).hexdigest()[:16]
    return out


def pirateface_lookup(ctx: Ctx, repo: str) -> dict:
    if not mg.REPO_RE.match(repo or ""):
        raise mg.SourceError("repo must look like author/model")
    ctx.cached = False
    data = ctx.json(f"{PIRATEFACE}/api/torrents?repo={quote(repo, safe='/')}")
    if not isinstance(data, dict) or not (data.get("magnet") or data.get("infohash")):
        raise FetchError(f"PirateFace has no torrent for {repo}", 404)
    infohash = str(data.get("infohash") or "").lower()
    link = data.get("magnet") or f"magnet:?xt=urn:btih:{infohash}&dn={quote(repo.split('/')[1])}"
    parsed = mg.parse_magnet(link)
    files = []
    for item in data.get("files") or []:
        sha = str(item.get("sha256") or "").lower()
        files.append({"path": mg.sanitize_text(item.get("path") or "", max_len=300),
                      "size_bytes": _int(item.get("size") or item.get("size_bytes")),
                      "sha256": sha if re.fullmatch(r"[0-9a-f]{64}", sha) else ""})
    quants: list[str] = []
    for q in data.get("quants") or []:
        label = ""
        if isinstance(q, str):
            label = q.strip()
        elif isinstance(q, dict):
            raw_name = q.get("name") or q.get("label") or q.get("id")
            if isinstance(raw_name, str) and raw_name.strip():
                label = raw_name.strip()
            else:
                for qf in q.get("files") or []:
                    qpath = str((qf or {}).get("path") or "")
                    m_q = re.search(r"(?:^|/)(UD-[A-Za-z0-9_]+|[IQF]\d+_[A-Za-z0-9_]+|BF16|F16|F32|INT\d+)(?:[/.-]|$)", qpath)
                    if m_q:
                        label = m_q.group(1)
                        break
                if not label and isinstance(q.get("quant"), str) and q["quant"].strip():
                    label = q["quant"].strip()[:16]
        if label:
            label = mg.sanitize_text(label, max_len=40)
            if label and label not in quants:
                quants.append(label)
    torrent = str(data.get("torrent") or "")
    return {
        "repo_id": mg.sanitize_text(data.get("repoId") or repo, max_len=200),
        "revision": mg.sanitize_text(data.get("revision") or "", max_len=100),
        "infohash": parsed["infohash"], "magnet": parsed["magnet"],
        "torrent_url": urljoin(PIRATEFACE, torrent) if torrent else "",
        "seeders": _int(data.get("seeders")), "leechers": _int(data.get("leechers")),
        "total_size_bytes": _int(data.get("totalSize") or data.get("size")) or sum(f["size_bytes"] for f in files),
        "quants": quants[:30], "files": files, "cached": ctx.cached,
    }


def search_pirateface(ctx: Ctx, query: str, limit: int) -> list:
    url = f"{HF}/api/models?" + urlencode(
        {"search": query, "limit": 12, "sort": "downloads", "direction": -1})
    repos = [m.get("id") or m.get("modelId") for m in ctx.json(url) if isinstance(m, dict)]
    if mg.REPO_RE.match(query):
        repos.insert(0, query)
    out, deadline = [], time.monotonic() + 30
    for repo in list(dict.fromkeys(r for r in repos if r))[:12]:
        if len(out) >= limit or time.monotonic() > deadline:
            break
        try:
            info = pirateface_lookup(ctx, repo)
        except (FetchError, mg.SourceError):
            continue
        out.append(_result(
            "pirateface", repo, repo_id=info["repo_id"], infohash=info["infohash"], magnet=info["magnet"],
            torrent_url=info["torrent_url"], size_bytes=info["total_size_bytes"], seeders=info["seeders"],
            leechers=info["leechers"], category="model", quants=info["quants"][:8], cached=info["cached"],
            has_sha256=any(f["sha256"] for f in info["files"])))
    return out


def search_archive(ctx: Ctx, query: str, limit: int) -> list:
    words = " ".join(re.findall(r"[\w.-]+", query)).lower()  # no Lucene operators
    if not words:
        return []
    params = [("q", f"({words}) AND format:(Archive BitTorrent)")]
    params += [("fl[]", f) for f in ("identifier", "title", "mediatype", "item_size", "downloads")]
    params += [("rows", 20), ("output", "json")]
    ctx.cached = False
    docs = ctx.json(f"{ARCHIVE}/advancedsearch.php?{urlencode(params)}")["response"]["docs"]
    out = []
    for doc in docs[:limit]:
        ident = str(doc.get("identifier") or "")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}", ident):
            continue
        kind = "media" if doc.get("mediatype") in ("movies", "audio", "image") else "files"
        out.append(_result(
            "archive", doc.get("title") or ident, category=kind, cached=ctx.cached,
            torrent_url=f"{ARCHIVE}/download/{ident}/{ident}_archive.torrent",
            size_bytes=_int(doc.get("item_size"))))
    return out


def parse_xml(data: bytes) -> ET.Element:
    if b"<!ENTITY" in data or b"\0" in data[:200]:
        raise FetchError("XML with entities or UTF-16 is refused")
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        raise FetchError("invalid XML") from None


def parse_feed(data: bytes, source: str, base: str = "") -> list:
    """RSS 2.0, Atom, Torznab XML and AcademicTorrents database.xml."""
    out = []
    for item in parse_xml(data).iter():
        if item.tag.split("}")[-1] not in ("item", "entry"):
            continue
        fields, attrs, links = {}, {}, []
        for node in item:
            tag = node.tag.split("}")[-1].lower()
            text = (node.text or "").strip()
            if tag == "attr":
                attrs[node.get("name", "").lower()] = node.get("value", "")
            elif tag in ("enclosure", "link"):
                link = node.get("url") or node.get("href") or text
                torrent = "bittorrent" in node.get("type", "") or tag == "enclosure"
                links.append((not torrent, link, node.get("length")))
            else:
                fields.setdefault(tag, text)
        title = fields.get("title")
        if not title:
            continue
        magnet = attrs.get("magneturl", "") or fields.get("magneturi", "")
        torrent_url, length = "", 0
        for is_page_link, link, size in sorted(links, key=lambda x: x[0]):
            length = length or _int(size)
            if link.startswith("magnet:"):
                magnet = magnet or link
            elif not torrent_url and link:
                is_torrent = link.split("?")[0].endswith(".torrent") or "/download" in link or not is_page_link
                if is_torrent:
                    torrent_url = urljoin(base, link)
        infohash = (attrs.get("infohash") or fields.get("infohash") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", infohash):
            infohash = ""
        if source == "academictorrents" and infohash:
            torrent_url = f"{ACADEMIC}/download/{infohash}.torrent"
        if not magnet and len(infohash) == 40:
            magnet = f"magnet:?xt=urn:btih:{infohash}&dn={quote(title[:150])}"
        if not (magnet or torrent_url):
            continue
        kind = (fields.get("category") or "").lower()
        out.append(_result(
            source, title, infohash=infohash, magnet=magnet, torrent_url=torrent_url,
            size_bytes=_int(attrs.get("size") or fields.get("size")) or length,
            seeders=_int(attrs.get("seeders")),
            leechers=max(0, _int(attrs.get("peers")) - _int(attrs.get("seeders"))),
            category="dataset" if "dataset" in kind else mg.suggest_category(title, []),
            summary=re.sub(r"<[^>]*>", " ", fields.get("description", ""))[:240]))
    return out


def _matches(item: dict, query: str) -> bool:
    text = f"{item['title']} {item['summary']}".lower()
    return all(word in text for word in query.lower().split())


def search_academic(ctx: Ctx, query: str, limit: int) -> list:
    ctx.cached = False
    data = ctx.get(f"{ACADEMIC}/database.xml", ttl=DAY, max_bytes=128 << 20, timeout=60)
    found = [i for i in parse_feed(data, "academictorrents") if _matches(i, query)][:limit]
    for item in found:
        item["cached"] = ctx.cached
    return found


def search_feed(ctx: Ctx, feed: dict, query: str, limit: int) -> list:
    url, key = feed["url"], feed.get("api_key", "")
    has_creds = False
    if feed["kind"] == "torznab":
        params = {"t": "search", "q": query, **({"apikey": key} if key else {})}
        url += ("&" if "?" in url else "?") + urlencode(params)
        has_creds = bool(key)
    ctx.cached = False
    data = ctx.get(
        url,
        allow_localhost=feed.get("allow_localhost", False),
        has_credentials=has_creds,
    )
    if data.lstrip()[:1] in (b"{", b"["):
        items = []
        try:
            doc = json.loads(data)
            rows = doc if isinstance(doc, list) else doc.get("Results") or doc.get("results") or []
            for row in rows:
                low = {k.lower(): v for k, v in row.items()}
                items.append(_result(
                    "custom_feeds", low.get("title", ""), magnet=low.get("magneturi") or low.get("magneturl") or "",
                    torrent_url=low.get("link") or low.get("downloadurl") or "",
                    infohash=str(low.get("infohash") or "").lower(), size_bytes=_int(low.get("size")),
                    seeders=_int(low.get("seeders")), leechers=_int(low.get("leechers"))))
        except (ValueError, AttributeError):
            raise FetchError("invalid JSON from feed") from None
    else:
        items = parse_feed(data, "custom_feeds", feed["url"])
    if feed["kind"] != "torznab":
        items = [i for i in items if _matches(i, query)]
    for item in items:
        item["cached"] = ctx.cached
        if key:  # never hand the key (raw or URL-encoded) back to the caller
            encoded_key = quote(key, safe="")
            for field in ("torrent_url", "magnet"):
                item[field] = item[field].replace(key, "{apikey:%s}" % feed["id"]).replace(
                    encoded_key, "{apikey:%s}" % feed["id"]
                )
    return items[:limit]


def relay_events(query: str, limit: int, timeout: float = 8) -> list:
    """NIP-35 kind 2003 events from the NostrFace relay."""
    try:
        from websockets.sync.client import connect
    except ImportError:
        raise FetchError("websockets is not installed") from None
    events, deadline = [], time.monotonic() + timeout
    try:
        with connect(RELAY, open_timeout=timeout, close_timeout=2, max_size=1 << 20) as ws:
            ws.send(json.dumps(["REQ", "rocko", {"kinds": [2003], "search": query, "limit": limit}]))
            while len(events) < limit:
                message = json.loads(ws.recv(timeout=max(0.1, deadline - time.monotonic())))
                if message[0] in ("EOSE", "CLOSED"):
                    break
                if message[0] == "EVENT":
                    events.append(message[2])
    except Exception as exc:  # offline relays must not break search
        if not events:
            raise FetchError(f"relay unavailable: {type(exc).__name__}") from None
    return events


def parse_event(event: dict) -> dict | None:
    tags = [t for t in event.get("tags", []) if isinstance(t, list) and len(t) > 1]
    first = {}
    for tag in tags:
        first.setdefault(tag[0], str(tag[1]))
    infohash = first.get("x", "").lower()
    if not re.fullmatch(r"[0-9a-f]{40}", infohash):
        return None
    title = first.get("title") or str(event.get("content", ""))[:100] or infohash
    link = f"magnet:?xt=urn:btih:{infohash}&dn={quote(title[:150])}"
    link += "".join(f"&tr={quote(str(t[1]), safe='')}" for t in tags if t[0] == "tracker")[:2000]
    size = sum(_int(t[2]) for t in tags if t[0] == "file" and len(t) > 2)
    files = [str(t[1]) for t in tags if t[0] == "file"]
    return _result("nostrface", title, infohash=infohash, magnet=link, size_bytes=size,
                   category=mg.suggest_category(title, files), summary=str(event.get("content", ""))[:240])


def search_nostrface(ctx: Ctx, query: str, limit: int) -> list:
    ctx.cached = False
    found = [parse_event(e) for e in relay_events(query, 50)]
    return [i for i in found if i and _matches(i, query)][:limit]
