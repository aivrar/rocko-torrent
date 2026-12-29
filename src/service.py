"""Tool implementations."""
from __future__ import annotations

import base64
import binascii
import importlib.metadata
import json
import platform
from pathlib import Path
import shutil
import time
import uuid
from urllib.parse import urlsplit

import connectors
import db
import engine
import gguf_safety
import magnet as mg
import paths
import search
import seeding
import verify

MAX_TORRENT = 4 << 20


class ToolError(RuntimeError):
    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code, self.extra = code, extra


class Env:
    def __init__(self, con, data_dir, db_path: str, read_only: bool):
        self.con, self.db_path, self.read_only = con, db_path, read_only
        self.cache_dir = data_dir / "cache"

    def ctx(self, use_cache: bool = True) -> connectors.Ctx:
        ttl = db.settings(self.con)["cache_ttl_seconds"]
        return connectors.Ctx(self.cache_dir, ttl, use_cache, not self.read_only)


def _check_revision(expected, current: int) -> None:
    if expected is not None and expected != current:
        raise ToolError("torrent.revision_conflict",
                        f"expected revision {expected}, current is {current}", current_revision=current)


def _version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return ""


def runtime_status(env: Env, a: dict) -> dict:
    lt = engine.load_libtorrent()
    ws = _version("websockets")
    missing, steps = [], []
    if lt is None:
        missing.append("libtorrent")
        steps.append("Install libtorrent==2.1.3 into this app's Python environment (needs Python 3.10-3.13 "
                     "for the prebuilt wheel). Until then you can search, preview and queue only.")
    if not ws:
        missing.append("websockets")
        steps.append("Install websockets==15.0.1 to search the NostrFace relay.")
    return {
        "ready": lt is not None, "python_version": platform.python_version(),
        "libtorrent_available": lt is not None,
        "libtorrent_version": str(getattr(lt, "__version__", "")) if lt else "",
        "websockets_available": bool(ws), "models_dir": str(paths.models_dir()),
        "datasets_dir": str(paths.datasets_dir()),
        "media_dir": db.settings(env.con)["custom_media_dir"] or str(paths.downloads_dir() / "media"),
        "cache_dir": str(env.cache_dir), "missing": missing, "steps": steps,
    }


def _free_bytes(path) -> int:
    while not path.exists() and path != path.parent:
        path = path.parent
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0


def preflight(env: Env, a: dict) -> dict:
    issues, resolved, free, size = [], "", 0, 0

    def issue(level, message):
        issues.append({"level": level, "message": message[:300]})

    source = (a.get("source_input") or "").strip()
    if source:
        try:
            if source.lower().startswith("magnet:"):
                size = mg.parse_magnet(source)["total_size_bytes"]
            elif urlsplit(source).scheme not in ("http", "https") and not mg.REPO_RE.match(
                    source.removeprefix("pirateface://")):
                raise mg.SourceError("use a magnet link, .torrent URL or author/model repo")
        except mg.SourceError as exc:
            issue("error", str(exc))
    try:
        if a.get("destination_dir"):
            target = paths.resolve_destination(a["destination_dir"])
        else:
            target = paths.base_for(a.get("category") or "files", "", db.settings(env.con))
        resolved, free = str(target), _free_bytes(target)
        if size > free:
            issue("error", "not enough free disk space")
        elif free < 2 << 30:
            issue("warning", "less than 2 GiB free at the destination")
    except paths.PathError as exc:
        issue("error", str(exc))
    if engine.load_libtorrent() is None:
        # A warning, not an error: adding still works and queues the download.
        issue("warning", "libtorrent is not installed; downloads stay queued (see runtime_status)")
    ready = engine.load_libtorrent() is not None and not any(i["level"] == "error" for i in issues)
    return {"ready": ready,
            "resolved_destination": resolved, "free_bytes": free, "issues": issues}


def search_catalogs(env: Env, a: dict) -> dict:
    query = a["query"].strip()
    if not query:
        raise ToolError("torrent.bad_field", "query is required")
    feeds = db.feeds(env.con)
    results, status, errors = search.run(
        env.ctx(a.get("use_cache", True)), query, a.get("sources") or [], a.get("limit") or 20, feeds)
    if errors and not env.read_only:
        now = int(time.time())
        with db.tx(env.con):
            for feed in db.feeds(env.con):
                if feed["id"] in errors:
                    feed.update(last_checked_at=now, last_error=errors[feed["id"]])
                    _store_feed(env.con, feed)
    return {"query": query, "results": results, "source_status": status}


def lookup_pirateface(env: Env, a: dict) -> dict:
    return connectors.pirateface_lookup(env.ctx(), a["repo"].strip())


def _fetch_torrent(env: Env, url: str) -> bytes:
    """Download a .torrent; feed settings supply the API key and any localhost permission."""
    local = False
    for feed in db.feeds(env.con):
        same = urlsplit(feed["url"])[:2] == urlsplit(url)[:2]
        marker = "{apikey:%s}" % feed["id"]
        if marker in url:
            if not same:
                raise ToolError("torrent.bad_source", "feed API key cannot be sent to a different host")
            url = url.replace(marker, feed.get("api_key", ""))
        local = local or (same and feed.get("enabled", True) and feed.get("allow_localhost", False))
    return env.ctx().get(url, max_bytes=MAX_TORRENT, allow_localhost=local)


def load_source(env: Env, source_type: str, value: str):
    """Return (parsed metadata, .torrent bytes or None, {path: sha256})."""
    value = value.strip()
    if source_type == "magnet":
        return mg.parse_magnet(value), None, {}
    if source_type in ("torrent_base64", "torrent_url"):
        if source_type == "torrent_url":
            data = _fetch_torrent(env, value)
        else:
            try:
                data = base64.b64decode(value, validate=True)
            except (binascii.Error, ValueError):
                raise ToolError("torrent.bad_source", "value is not valid base64") from None
        return mg.parse_torrent_bytes(data), data, {}
    info = connectors.pirateface_lookup(env.ctx(), value.removeprefix("pirateface://").strip("/"))
    hashes = {f["path"]: f["sha256"] for f in info["files"] if f["sha256"]}
    parsed, data = None, None
    if info["torrent_url"]:
        try:
            data = _fetch_torrent(env, info["torrent_url"])
            parsed = mg.parse_torrent_bytes(data)
        except (connectors.FetchError, mg.SourceError):
            data = None
        if parsed and parsed["infohash"] != info["infohash"]:
            raise ToolError("torrent.hash_mismatch", "PirateFace .torrent does not match its infohash")
    if parsed is None:
        data = None
        parsed = mg.parse_magnet(info["magnet"])
        parsed["name"] = info["repo_id"].split("/")[-1]
        parsed["files"] = [{"index": i, **f} for i, f in enumerate(info["files"])]
        parsed["file_count"] = len(parsed["files"])
        parsed["total_size_bytes"] = info["total_size_bytes"]
        parsed["suggested_slug"] = mg.slugify(parsed["name"])
    for item in parsed["files"]:
        item["sha256"] = verify.expected_hash(item["path"], hashes)
    parsed["suggested_category"] = "model"
    return parsed, data, hashes


def parse_torrent(env: Env, a: dict) -> dict:
    parsed, _, _ = load_source(env, a["source_type"], a["value"])
    return {"source_type": a["source_type"], **parsed}


def _destination(env: Env, a: dict, settings: dict, slug: str, infohash: str) -> str:
    if a.get("destination_dir"):
        base = paths.resolve_destination(a["destination_dir"])
    else:
        base = paths.base_for(a["category"], a.get("destination_preset", ""), settings)
    dest = paths.resolve_destination(str(base / slug))
    used = any(t["destination_dir"] == str(dest) for t in db.torrents(env.con)) or dest.is_file() \
        or dest.is_dir() and any(dest.iterdir())
    taken = used and db.get_meta(env.con, f"dir:{dest}") != infohash  # same torrent may reuse its folder
    if taken:  # never write into another download's (or the user's) files
        dest = paths.resolve_destination(str(base / f"{slug}-{infohash[:8]}"))
    return str(dest)


def torrent_add(env: Env, a: dict) -> dict:
    settings = db.settings(env.con)
    parsed, blob, hashes = load_source(env, a["source_type"], a["value"])
    selected = sorted(set(a.get("selected_files") or []))
    # A plain magnet has no file list yet, so there is nothing to check against.
    if parsed["files"] and not set(selected) <= {f["index"] for f in parsed["files"]}:
        raise ToolError("torrent.bad_field", "selected_files has an index that does not exist")
    infohash = parsed["infohash"]
    slug = mg.slugify(a.get("slug") or parsed["suggested_slug"])
    torrent_id = "tor-" + uuid.uuid4().hex[:12]
    data = {
        "name": parsed["name"][:200], "desired": "active" if a.get("start_immediately", True) else "paused",
        "magnet": parsed["magnet"], "hashes": hashes, "selected_files": selected,
        "seeding_policy": a.get("seeding_policy") or settings["default_seeding_policy"],
        "target_ratio": a.get("target_ratio", settings["default_target_ratio"]),
        "max_seed_minutes": a.get("max_seed_minutes", settings["default_max_seed_minutes"]),
    }
    stats = {
        "status": "queued" if data["desired"] == "active" else "paused",
        "total_size_bytes": parsed["total_size_bytes"],
        # Magnet file lists are replaced by the engine once metadata arrives.
        "files": parsed["files"],
        "sha256_status": "pending" if hashes else "not_available",
    }
    with db.tx(env.con):
        if env.con.execute("SELECT 1 FROM torrents WHERE infohash=?", (infohash,)).fetchone():
            raise ToolError("torrent.duplicate", "this torrent is already in the queue")
        data["destination_dir"] = _destination(env, a, settings, slug, infohash)
        env.con.execute(
            "INSERT INTO torrents (id, infohash, category, revision, added_ns, data, stats, torrent_blob) "
            "VALUES (?,?,?,1,?,?,?,?)",
            (torrent_id, infohash, a["category"], time.time_ns(), json.dumps(data), json.dumps(stats), blob))
        db.set_meta(env.con, f"dir:{data['destination_dir']}", infohash)
        db.bump(env.con)
    started = data["desired"] == "active" and engine.ensure_worker(env.db_path)
    return {"torrent_id": torrent_id, "revision": 1, "name": data["name"], "infohash": infohash,
            "status": stats["status"], "destination_dir": data["destination_dir"],
            "seeding_policy": data["seeding_policy"], "engine_started": bool(started)}


LIVE = ("metadata", "downloading", "verifying", "seeding")


def _view(row: dict, alive: bool) -> dict:
    out = {k: row.get(k, "") for k in (
        "torrent_id", "name", "infohash", "category", "status", "seeding_policy", "destination_dir",
        "sha256_status", "error")}
    for key in ("revision", "progress", "download_bps", "upload_bps", "peers", "seeds", "ratio",
                "target_ratio", "max_seed_minutes", "total_size_bytes", "downloaded_bytes", "uploaded_bytes"):
        out[key] = row.get(key, 0)
    if not alive:
        out.update(download_bps=0, upload_bps=0, peers=0, seeds=0)
        if out["status"] in LIVE:
            out["status"] = "queued"
    return out


def _scan_gguf_path(raw: str) -> dict:
    target = Path(raw)
    if not target.is_absolute(): raise ToolError("gguf.invalid_path", "path must be absolute.")
    try:
        parent = paths.resolve_destination(str(target.parent))
        target = paths.child(parent, target.name)
    except (paths.PathError, OSError) as exc:
        raise ToolError("gguf.invalid_path", str(exc)) from exc
    if not target.is_file() or target.is_symlink() or target.suffix.lower() != ".gguf":
        raise ToolError("gguf.invalid_path", "path must be a regular .gguf file in an allowed storage folder.")
    return {"path": str(target), **gguf_safety.scan(target)}


def gguf_safety_scan(env: Env, a: dict) -> dict:
    if "path" in a:
        result = _scan_gguf_path(a["path"])
        return {**result, "files_scanned": 1, "scans": [{k: result[k] for k in ("path", "valid_gguf", "suspicious", "status", "findings")}]}
    torrent_id = a.get("torrent_id")
    if not torrent_id: raise ToolError("torrent.bad_field", "path or torrent_id is required.")
    row = db.torrent(env.con, torrent_id)
    if row is None or row.get("desired") == "removed": raise ToolError("torrent.not_found", "no such torrent")
    if row.get("category") != "model": raise ToolError("gguf.invalid_torrent", "GGUF scanning is available for model torrents.")
    if not row.get("complete"): raise ToolError("torrent.not_complete", "wait for the download to finish before scanning GGUF files.")
    scans = []
    base = row.get("destination_dir", "")
    for item in (row.get("files") or [])[:500]:
        rel = item.get("path", "") if isinstance(item, dict) else ""
        if not isinstance(rel, str) or not rel.lower().endswith(".gguf"): continue
        try: result = _scan_gguf_path(str(paths.child(paths.resolve_destination(base), rel)))
        except (paths.PathError, ToolError, OSError): continue
        scans.append({k: result[k] for k in ("path", "valid_gguf", "suspicious", "status", "findings")})
        if len(scans) >= 50: break
    status = (
        "no_gguf"
        if not scans
        else "rejected"
        if any(x["status"] == "rejected" for x in scans)
        else "suspicious"
        if any(x["suspicious"] for x in scans)
        else "clean"
    )
    return {"torrent_id": torrent_id, "files_scanned": len(scans), "suspicious": any(x["suspicious"] for x in scans), "status": status, "scans": scans}


def torrent_list(env: Env, a: dict) -> dict:
    rows = [r for r in db.torrents(env.con) if r["desired"] != "removed"]
    ready = engine.load_libtorrent() is not None
    alive = ready and engine.worker_alive(env.db_path)
    wanted = any(r["desired"] == "active" and r.get("status") in LIVE + ("queued",) for r in rows)
    if ready and not alive and wanted and not env.read_only:
        alive = engine.ensure_worker(env.db_path)  # resume after a restart
    views = [_view(r, alive) for r in rows]
    totals = {"active_downloads": sum(v["status"] in ("metadata", "downloading") for v in views),
              "active_seeds": sum(v["status"] == "seeding" for v in views)}
    if a.get("status_filter") not in (None, "", "all"):
        views = [v for v in views if v["status"] == a["status_filter"]]
    if a.get("category_filter") not in (None, "", "all"):
        views = [v for v in views if v["category"] == a["category_filter"]]
    offset = a.get("offset", 0)
    return {"total": len(views), **totals, "engine_ready": ready,
            "revision": db.get_meta(env.con, "revision", 0),
            "torrents": views[offset: offset + a.get("limit", 50)]}


def torrent_control(env: Env, a: dict) -> dict:
    action, torrent_id = a["action"], a["torrent_id"]
    removed = False
    with db.tx(env.con):
        row = db.torrent(env.con, torrent_id)
        if row is None or row["desired"] == "removed":
            raise ToolError("torrent.not_found", "no such torrent")
        _check_revision(a.get("expected_revision"), row["revision"])
        complete = bool(row.get("complete"))
        policy = {k: a[k] for k in ("seeding_policy", "target_ratio", "max_seed_minutes") if k in a}
        changes, stats = {}, {}
        if action in ("stop_seeding", "start_seeding") and not complete:
            raise ToolError("torrent.not_complete", "the download has not finished yet")
        if action == "pause":
            changes, stats = {"desired": "paused"}, {"status": "paused"}
        elif action == "resume":
            changes = {"desired": "active"}
            stats = {"status": "queued", "error": ""}
        elif action == "stop_seeding":
            changes, stats = {"desired": "stopped"}, {"status": "completed"}
        elif action == "start_seeding":
            chosen = policy.get("seeding_policy", row["seeding_policy"])
            if chosen == "download_only":
                chosen = "seed_forever"
            changes = {**policy, "desired": "active", "seeding_policy": chosen}
            stats = {"status": "queued", "seed_seconds": 0}
        elif action == "set_policy":
            if "seeding_policy" not in policy:
                raise ToolError("torrent.bad_field", "set_policy needs seeding_policy")
            changes = policy
        elif action == "verify_hashes":
            changes = {"verify_requested": time.time_ns()}
            if row.get("hashes"):
                stats = {"sha256_status": "pending"}
        else:  # remove
            changes = {"desired": "removed", "delete_files": bool(a.get("delete_files", False))}
            removed = True
        revision = db.update_data(env.con, torrent_id, changes)
        db.update_stats(env.con, torrent_id, stats)
    row = db.torrent(env.con, torrent_id)
    ready = engine.load_libtorrent() is not None
    if removed and not (ready and engine.worker_alive(env.db_path)):
        if row.get("delete_files"):
            verify.delete_files(row["destination_dir"], row.get("files") or [])
        with db.tx(env.con):
            env.con.execute("DELETE FROM torrents WHERE id=?", (torrent_id,))
            db.bump(env.con)
    elif not removed and action != "pause" and ready:
        engine.ensure_worker(env.db_path)
    return {"torrent_id": torrent_id, "status": "removed" if removed else row.get("status", "queued"),
            "seeding_policy": row["seeding_policy"], "sha256_status": row.get("sha256_status", "not_available"),
            "revision": revision, "removed": removed}


def settings_get(env: Env, a: dict) -> dict:
    return {"revision": db.get_meta(env.con, "settings_revision", 0), "settings": db.settings(env.con)}


def settings_save(env: Env, a: dict) -> dict:
    changes = {k: v for k, v in a.items() if k != "expected_revision"}
    for key in ("custom_media_dir", "custom_files_dir"):
        if changes.get(key):
            changes[key] = str(paths.resolve_destination(changes[key]))
    with db.tx(env.con):
        _check_revision(a["expected_revision"], db.get_meta(env.con, "settings_revision", 0))
        db.set_meta(env.con, "settings", {**db.settings(env.con), **changes})
        db.bump(env.con, "settings_revision")
    return settings_get(env, {})


def _store_feed(con, feed: dict) -> None:
    data = {k: v for k, v in feed.items() if k not in ("id", "revision")}
    con.execute(
        "INSERT INTO feeds (id, revision, data) VALUES (?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET revision=excluded.revision, data=excluded.data",
        (feed["id"], feed["revision"], json.dumps(data)))


def feed_list(env: Env, a: dict) -> dict:
    feeds = [{
        "id": f["id"], "name": f["name"], "kind": f["kind"], "url": f["url"], "enabled": f["enabled"],
        "has_api_key": bool(f.get("api_key")), "allow_localhost": f["allow_localhost"],
        "last_checked_at": f.get("last_checked_at", 0), "last_error": f.get("last_error", ""),
        "revision": f["revision"]} for f in db.feeds(env.con)]
    return {"revision": db.get_meta(env.con, "feeds_revision", 0), "feeds": feeds}


def feed_save(env: Env, a: dict) -> dict:
    name, url = a["name"].strip(), a["url"].strip()
    parts = urlsplit(url)
    if not name or parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
        raise ToolError("torrent.bad_field", "name and a plain http(s) url are required")
    if "apikey=" in parts.query.lower():
        raise ToolError("torrent.bad_field", "put the API key in api_key, not in the url")
    with db.tx(env.con):
        feeds = db.feeds(env.con)
        if a.get("feed_id"):
            old = next((f for f in feeds if f["id"] == a["feed_id"]), None)
            if old is None:
                raise ToolError("torrent.not_found", "no such feed")
            _check_revision(a.get("expected_revision"), old["revision"])
            if old.get("api_key") and "api_key" not in a and urlsplit(old["url"])[:2] != parts[:2]:
                raise ToolError("torrent.bad_field", "re-enter api_key when changing the feed's host")
        else:
            if len(feeds) >= 20:
                raise ToolError("torrent.limit", "at most 20 feeds")
            old = {"id": "feed-" + uuid.uuid4().hex[:10], "revision": 0}
        feed = {**old, "name": name, "kind": a["kind"], "url": url, "revision": old["revision"] + 1,
                "api_key": a.get("api_key", old.get("api_key", "")),
                "enabled": a.get("enabled", old.get("enabled", True)),
                "allow_localhost": a.get("allow_localhost", old.get("allow_localhost", False))}
        _store_feed(env.con, feed)
        db.bump(env.con, "feeds_revision")
    return {"feed_id": feed["id"], "revision": feed["revision"]}


def feed_delete(env: Env, a: dict) -> dict:
    with db.tx(env.con):
        old = next((f for f in db.feeds(env.con) if f["id"] == a["feed_id"]), None)
        if old is None:
            raise ToolError("torrent.not_found", "no such feed")
        _check_revision(a.get("expected_revision"), old["revision"])
        env.con.execute("DELETE FROM feeds WHERE id=?", (a["feed_id"],))
        db.bump(env.con, "feeds_revision")
    return {"feed_id": a["feed_id"], "deleted": True}
