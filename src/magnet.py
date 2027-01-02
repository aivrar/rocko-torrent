"""Magnet URI and .torrent metadata parsing (v1, v2 and hybrid)."""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import re
import socket
from urllib.parse import parse_qs, quote, urlsplit

import bencode

REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")
MODEL_EXT = (".safetensors", ".gguf", ".ckpt", ".pt", ".pth", ".onnx")
DATA_EXT = (".parquet", ".arrow", ".jsonl", ".csv", ".tfrecord")
MEDIA_EXT = (".mp4", ".mkv", ".webm", ".mp3", ".flac", ".wav", ".ogg", ".png", ".jpg", ".jpeg")

_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")
_CGNAT = ipaddress.IPv4Network("100.64.0.0/10")
_BENCHMARK = ipaddress.IPv4Network("198.18.0.0/15")
_DISALLOWED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".localdomain",
    ".lan",
    ".home",
    ".home.arpa",
    ".corp",
    ".intranet",
    ".arpa",
)
_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_ANSI_ESC_RE = re.compile(
    r"\x1b(?:"
    r"\[[0-?]*[ -/]*[@-~]"
    r"|\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|[@-Z\\-_]"
    r")"
)
_CTRL_INLINE_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_CTRL_KEEP_NL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]+")


def sanitize_text(text: str, *, max_len: int | None = None, single_line: bool = True) -> str:
    """Strip ANSI escape sequences and C0/C1 control characters from external text."""
    cleaned = _ANSI_ESC_RE.sub("", str(text or ""))
    if single_line:
        cleaned = _CTRL_INLINE_RE.sub(" ", cleaned).strip()
    else:
        cleaned = _CTRL_KEEP_NL_RE.sub("", cleaned)
    if max_len is not None:
        cleaned = cleaned[:max_len]
    return cleaned


class SourceError(ValueError):
    pass


def _parse_c_int(token: str) -> int:
    if token.startswith(("0x", "0X")):
        return int(token, 16)
    if len(token) > 1 and token.startswith("0"):
        return int(token, 8)
    return int(token, 10)


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if re.fullmatch(r"[0-9a-fxA-FX.]+", host):
        try:
            return ipaddress.ip_address(socket.inet_aton(host))
        except OSError:
            pass
        parts = host.split(".")
        if 1 <= len(parts) <= 4:
            try:
                vals = [_parse_c_int(p) for p in parts]
            except ValueError:
                return None
            if all(v >= 0 for v in vals):
                if len(vals) == 1 and vals[0] <= 0xFFFFFFFF:
                    return ipaddress.IPv4Address(vals[0])
                if len(vals) == 2 and vals[0] <= 0xFF and vals[1] <= 0xFFFFFF:
                    return ipaddress.IPv4Address((vals[0] << 24) | vals[1])
                if len(vals) == 3 and vals[0] <= 0xFF and vals[1] <= 0xFF and vals[2] <= 0xFFFF:
                    return ipaddress.IPv4Address((vals[0] << 24) | (vals[1] << 16) | vals[2])
                if len(vals) == 4 and all(v <= 0xFF for v in vals):
                    return ipaddress.IPv4Address((vals[0] << 24) | (vals[1] << 16) | (vals[2] << 8) | vals[3])
    return None


def is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.sixtofour is not None and not is_public_ip(ip.sixtofour):
            return False
        if ip.teredo is not None and not is_public_ip(ip.teredo[1]):
            return False
        if ip in _NAT64_WELL_KNOWN or ip in _NAT64_LOCAL:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            if not is_public_ip(embedded):
                return False
    else:
        if ip in _CGNAT or ip in _BENCHMARK:
            return False
    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_unspecified
        and not ip.is_multicast
        and not ip.is_reserved
    )


def is_public_host(host: str, *, resolve_dns: bool = False, port: int = 80) -> bool:
    if not isinstance(host, str):
        return False
    clean = host.strip().strip("[]").rstrip(".").lower()
    if not clean or len(clean) > 253 or "%" in clean or any(ord(c) <= 32 or ord(c) == 127 for c in clean):
        return False
    ip = _parse_ip_literal(clean)
    if ip is not None:
        return is_public_ip(ip)
    if clean == "localhost" or "." not in clean or any(clean.endswith(sfx) for sfx in _DISALLOWED_HOST_SUFFIXES):
        return False
    if not all(_LABEL_RE.fullmatch(label) for label in clean.split(".")):
        return False
    if resolve_dns:
        try:
            infos = socket.getaddrinfo(clean, port)
        except OSError:
            return False
        if not infos:
            return False
        for entry in infos:
            addr = entry[4][0].split("%")[0]
            try:
                resolved_ip = ipaddress.ip_address(addr)
            except ValueError:
                return False
            if not is_public_ip(resolved_ip):
                return False
    return True


def _is_safe_url(url: str, *, allowed_schemes: tuple[str, ...], resolve_dns: bool = False) -> bool:
    if not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 2048 or any(ord(c) <= 32 or ord(c) == 127 for c in cleaned):
        return False
    try:
        parts = urlsplit(cleaned)
        port = parts.port
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if scheme not in allowed_schemes:
        return False
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    host = parts.hostname or ""
    effective_port = port or (443 if scheme == "https" else 80)
    return is_public_host(host, resolve_dns=resolve_dns, port=effective_port)


def is_safe_tracker_url(url: str, *, resolve_dns: bool = False) -> bool:
    return _is_safe_url(url, allowed_schemes=("http", "https", "udp"), resolve_dns=resolve_dns)


def is_safe_web_seed_url(url: str, *, resolve_dns: bool = False) -> bool:
    return _is_safe_url(url, allowed_schemes=("http", "https"), resolve_dns=resolve_dns)


def build_canonical_magnet(v1: str, v2: str, name: str, trackers: list[str], *, max_trackers: int = 20) -> str:
    """Reconstruct a canonical magnet URI containing only validated xt, dn, and public trackers."""
    params: list[str] = []
    if v1:
        params.append(f"xt=urn:btih:{v1}")
    if v2:
        params.append(f"xt=urn:btmh:1220{v2}")
    if name:
        params.append(f"dn={quote(name[:300])}")
    for tracker in list(dict.fromkeys(t.strip() for t in trackers if is_safe_tracker_url(t)))[:max_trackers]:
        params.append(f"tr={quote(tracker, safe='')}")
    return "magnet:?" + "&".join(params)


def slugify(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name or "").strip("-._")[:80].rstrip("-._")
    return slug.lower() or "torrent"


def suggest_category(name: str, paths: list) -> str:
    names = [p.lower() for p in paths] or [name.lower()]
    for category, exts in (("model", MODEL_EXT), ("dataset", DATA_EXT), ("media", MEDIA_EXT)):
        if any(n.endswith(exts) for n in names):
            return category
    return "files"


def safe_relpath(parts: list) -> str:
    """Join torrent path components, refusing anything that could escape the folder."""
    if not parts:
        raise SourceError("empty file path in torrent")
    for part in parts:
        if part in ("", ".", "..") or any(c in "/\\" or ord(c) < 32 or ord(c) == 127 for c in part) or re.match(r"^[A-Za-z]:", part):
            raise SourceError(f"unsafe path component in torrent: {part!r}")
    return "/".join(parts)


def _text(value) -> str:
    if not isinstance(value, bytes):
        raise SourceError("expected a string in torrent metadata")
    return value.decode("utf-8", "replace")


def _result(name, infohash, is_v2, files, trackers, web_seeds, magnet) -> dict:
    paths = [f["path"] for f in files]
    return {
        "name": name,
        "infohash": infohash,
        "is_v2": is_v2,
        "total_size_bytes": sum(f["size_bytes"] for f in files),
        "file_count": len(files),
        "files": files,
        "trackers": list(dict.fromkeys(trackers)),
        "web_seeds": list(dict.fromkeys(web_seeds)),
        "suggested_category": suggest_category(name, paths),
        "suggested_slug": slugify(name),
        "magnet": magnet,
    }


def parse_magnet(uri: str) -> dict:
    uri = (uri or "").strip()
    if len(uri) > 16384 or not uri.lower().startswith("magnet:?"):
        raise SourceError("not a magnet: URI")
    query = parse_qs(urlsplit(uri).query)
    v1 = v2 = ""
    for xt in query.get("xt", []):
        low = xt.lower()
        if low.startswith("urn:btih:"):
            raw = xt[9:]
            if re.fullmatch(r"[0-9a-fA-F]{40}", raw):
                v1 = raw.lower()
            elif re.fullmatch(r"[A-Za-z2-7]{32}", raw):
                v1 = base64.b32decode(raw.upper()).hex()
        elif re.fullmatch(r"urn:btmh:1220[0-9a-f]{64}", low):
            v2 = low[13:]
    if not (v1 or v2):
        raise SourceError("magnet has no valid btih or btmh infohash")
    raw_name = (query.get("dn") or [v1 or v2])[0]
    name = sanitize_text(raw_name, max_len=300) or (v1 or v2)
    trackers = [t.strip() for t in query.get("tr", []) if is_safe_tracker_url(t)]
    web_seeds = [w.strip() for w in query.get("ws", []) if is_safe_web_seed_url(w)]
    canonical = build_canonical_magnet(v1, v2, name, trackers)
    result = _result(name, v1 or v2, bool(v2), [], trackers, web_seeds, canonical)
    size = (query.get("xl") or ["0"])[0]
    result["total_size_bytes"] = int(size) if size.isdigit() and len(size) < 16 else 0
    return result


def _walk_tree(tree: dict, prefix: list, out: list) -> None:
    for key, node in tree.items():
        if not isinstance(node, dict):
            raise SourceError("invalid file tree")
        if key == b"":
            out.append((prefix, node.get(b"length", 0)))
        else:
            _walk_tree(node, prefix + [_text(key)], out)


def sanitize_torrent_blob(data: bytes, *, resolve_dns: bool = False) -> bytes:
    """Strip non-public trackers, web-seeds, and DHT nodes from a .torrent while preserving raw `info`."""
    try:
        top = bencode.decode(data)
        if not isinstance(top, dict) or b"info" not in top or not isinstance(top[b"info"], dict):
            raise SourceError("invalid .torrent file: missing info dictionary")
        raw_info = bencode.raw_value(data, b"info")
        if raw_info is None:
            raise SourceError("invalid .torrent file: missing raw info dictionary")
    except SourceError:
        raise
    except bencode.BencodeError as exc:
        raise SourceError(f"invalid .torrent file: {exc}") from None

    cleaned: dict[bytes, object] = {}
    for key, val in top.items():
        if key == b"info":
            continue
        if key == b"announce":
            if isinstance(val, bytes) and is_safe_tracker_url(_text(val), resolve_dns=resolve_dns):
                cleaned[key] = val.strip()
        elif key == b"announce-list":
            if isinstance(val, list):
                tiers = []
                for tier in val:
                    if not isinstance(tier, list):
                        continue
                    safe_tier = [
                        t.strip()
                        for t in tier
                        if isinstance(t, bytes) and is_safe_tracker_url(_text(t), resolve_dns=resolve_dns)
                    ]
                    if safe_tier:
                        tiers.append(safe_tier)
                if tiers:
                    cleaned[key] = tiers
        elif key in (b"url-list", b"httpseeds"):
            raw_list = [val] if isinstance(val, bytes) else (val if isinstance(val, list) else [])
            safe_seeds = [
                s.strip()
                for s in raw_list
                if isinstance(s, bytes) and is_safe_web_seed_url(_text(s), resolve_dns=resolve_dns)
            ]
            if safe_seeds:
                cleaned[key] = safe_seeds[0] if isinstance(val, bytes) else safe_seeds
        elif key == b"nodes":
            if isinstance(val, list):
                safe_nodes = []
                for node in val:
                    if (
                        isinstance(node, list)
                        and len(node) == 2
                        and isinstance(node[0], bytes)
                        and isinstance(node[1], int)
                        and 1 <= node[1] <= 65535
                        and is_public_host(_text(node[0]), resolve_dns=resolve_dns, port=node[1])
                    ):
                        safe_nodes.append(node)
                if safe_nodes:
                    cleaned[key] = safe_nodes
        else:
            cleaned[key] = val

    items = sorted([*cleaned.items(), (b"info", None)], key=lambda pair: pair[0])
    parts = [b"d"]
    for k, v in items:
        parts.append(bencode.encode(k))
        parts.append(raw_info if k == b"info" else bencode.encode(v))
    parts.append(b"e")
    return b"".join(parts)


def parse_torrent_bytes(data: bytes) -> dict:
    try:
        top = bencode.decode(data)
        if not isinstance(top, dict):
            raise SourceError("invalid .torrent file: top-level must be a dictionary")
        info = top[b"info"]
        if not isinstance(info, dict):
            raise SourceError("invalid .torrent file: info must be a dictionary")
        raw_info = bencode.raw_value(data, b"info")
        if raw_info is None:
            raise SourceError("invalid .torrent file: missing raw info")
        name = _text(info.get(b"name.utf-8", info.get(b"name")))
        safe_relpath([name])
        is_v2 = info.get(b"meta version") == 2
        entries: list = []
        if b"files" in info:  # v1 or hybrid multi-file
            if not isinstance(info[b"files"], list):
                raise SourceError("invalid files list in torrent")
            for item in info[b"files"]:
                if not isinstance(item, dict):
                    raise SourceError("invalid file entry in torrent")
                attr = item.get(b"attr", b"")
                if not isinstance(attr, bytes):
                    raise SourceError("invalid file attr in torrent")
                if b"p" in attr:
                    continue  # padding file
                parts = [_text(p) for p in item.get(b"path.utf-8", item.get(b"path"))]
                entries.append(([name] + parts, item[b"length"]))
        elif b"length" in info:
            entries.append(([name], info[b"length"]))
        elif is_v2:
            tree: list = []
            _walk_tree(info[b"file tree"], [], tree)
            single = len(tree) == 1 and tree[0][0] == [name]
            entries = [(parts if single else [name] + parts, size) for parts, size in tree]
        files = []
        for index, (parts, size) in enumerate(entries):
            if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                raise SourceError("invalid file length")
            files.append({"index": index, "path": safe_relpath(parts), "size_bytes": size, "sha256": ""})
        if not files:
            raise SourceError("torrent has no files")
        raw_trackers = []
        if top.get(b"announce"):
            raw_trackers.append(_text(top[b"announce"]))
        for tier in top.get(b"announce-list", []):
            if isinstance(tier, list):
                raw_trackers.extend(_text(t) for t in tier if isinstance(t, bytes))
        trackers = [t.strip() for t in raw_trackers if is_safe_tracker_url(t)]
        raw_seeds = []
        for seed_key in (b"url-list", b"httpseeds"):
            seeds = top.get(seed_key, [])
            seeds = [seeds] if isinstance(seeds, bytes) else (seeds if isinstance(seeds, list) else [])
            raw_seeds.extend(_text(s) for s in seeds if isinstance(s, bytes) and s)
        web_seeds = [s.strip() for s in raw_seeds if is_safe_web_seed_url(s)]
    except SourceError:
        raise
    except (bencode.BencodeError, KeyError, TypeError, AttributeError) as exc:
        raise SourceError(f"invalid .torrent file: {exc}") from None
    v1 = "" if is_v2 and b"pieces" not in info else hashlib.sha1(raw_info).hexdigest()
    v2 = hashlib.sha256(raw_info).hexdigest() if is_v2 else ""
    magnet = build_canonical_magnet(v1, v2, name, trackers, max_trackers=5)
    return _result(name, v1 or v2, is_v2, files, trackers, web_seeds, magnet)
