"""Magnet URI and .torrent metadata parsing (v1, v2 and hybrid)."""
from __future__ import annotations

import base64
import hashlib
import re
from urllib.parse import parse_qs, quote, urlsplit

import bencode

REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")
MODEL_EXT = (".safetensors", ".gguf", ".ckpt", ".pt", ".pth", ".onnx")
DATA_EXT = (".parquet", ".arrow", ".jsonl", ".csv", ".tfrecord")
MEDIA_EXT = (".mp4", ".mkv", ".webm", ".mp3", ".flac", ".wav", ".ogg", ".png", ".jpg", ".jpeg")


class SourceError(ValueError):
    pass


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
    name = (query.get("dn") or [v1 or v2])[0][:300]
    result = _result(name, v1 or v2, bool(v2), [], query.get("tr", []), query.get("ws", []), uri)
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


def parse_torrent_bytes(data: bytes) -> dict:
    try:
        top = bencode.decode(data)
        info = top[b"info"]
        raw_info = bencode.raw_value(data, b"info")
        name = _text(info.get(b"name.utf-8", info.get(b"name")))
        safe_relpath([name])
        is_v2 = info.get(b"meta version") == 2
        entries: list = []
        if b"files" in info:  # v1 or hybrid multi-file
            for item in info[b"files"]:
                if b"p" in item.get(b"attr", b""):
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
            if not isinstance(size, int) or size < 0:
                raise SourceError("invalid file length")
            files.append({"index": index, "path": safe_relpath(parts), "size_bytes": size, "sha256": ""})
        if not files:
            raise SourceError("torrent has no files")
        trackers = []
        if top.get(b"announce"):
            trackers.append(_text(top[b"announce"]))
        for tier in top.get(b"announce-list", []):
            trackers.extend(_text(t) for t in tier)
        seeds = top.get(b"url-list", [])
        seeds = [seeds] if isinstance(seeds, bytes) else seeds
        web_seeds = [_text(s) for s in seeds if s]
    except SourceError:
        raise
    except (bencode.BencodeError, KeyError, TypeError, AttributeError) as exc:
        raise SourceError(f"invalid .torrent file: {exc}") from None
    v1 = "" if is_v2 and b"pieces" not in info else hashlib.sha1(raw_info).hexdigest()
    v2 = hashlib.sha256(raw_info).hexdigest() if is_v2 else ""
    xt = []
    if v1:
        xt.append(f"xt=urn:btih:{v1}")
    if v2:
        xt.append(f"xt=urn:btmh:1220{v2}")
    magnet = "magnet:?" + "&".join(xt + [f"dn={quote(name)}"] + [f"tr={quote(t, safe='')}" for t in trackers[:5]])
    return _result(name, v1 or v2, is_v2, files, trackers, web_seeds, magnet)
