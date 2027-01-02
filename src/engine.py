"""libtorrent download/seed worker. Runs detached; the DB is its only interface."""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db  # noqa: E402
import magnet as mg  # noqa: E402
import paths  # noqa: E402
import seeding  # noqa: E402
import verify  # noqa: E402

IDLE_EXIT = 60

_BLOCKED_IP_RANGES = (
    # IPv4 unspecified, RFC1918, CGNAT, loopback, link-local, doc/benchmark/multicast/reserved
    ("0.0.0.0", "0.255.255.255"),
    ("10.0.0.0", "10.255.255.255"),
    ("100.64.0.0", "100.127.255.255"),
    ("127.0.0.0", "127.255.255.255"),
    ("169.254.0.0", "169.254.255.255"),
    ("172.16.0.0", "172.31.255.255"),
    ("192.0.0.0", "192.0.0.255"),
    ("192.0.2.0", "192.0.2.255"),
    ("192.168.0.0", "192.168.255.255"),
    ("198.18.0.0", "198.19.255.255"),
    ("198.51.100.0", "198.51.100.255"),
    ("203.0.113.0", "203.0.113.255"),
    ("224.0.0.0", "255.255.255.255"),
    # IPv6 unspecified, loopback, IPv4-mapped non-public, NAT64, ULA, link-local, multicast
    ("::", "::1"),
    ("::ffff:0.0.0.0", "::ffff:0.255.255.255"),
    ("::ffff:10.0.0.0", "::ffff:10.255.255.255"),
    ("::ffff:100.64.0.0", "::ffff:100.127.255.255"),
    ("::ffff:127.0.0.0", "::ffff:127.255.255.255"),
    ("::ffff:169.254.0.0", "::ffff:169.254.255.255"),
    ("::ffff:172.16.0.0", "::ffff:172.31.255.255"),
    ("::ffff:192.168.0.0", "::ffff:192.168.255.255"),
    ("64:ff9b::", "64:ff9b::ffff:ffff"),
    ("64:ff9b:1::", "64:ff9b:1:ffff:ffff:ffff:ffff:ffff"),
    ("fc00::", "fdff:ffff:ffff:ffff:ffff:ffff:ffff:ffff"),
    ("fe80::", "febf:ffff:ffff:ffff:ffff:ffff:ffff:ffff"),
    ("ff00::", "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff"),
)


def _configure_ip_filter(session, lt) -> None:
    """Install a libtorrent IP filter blocking loopback, link-local, unspecified, and RFC1918 ranges."""
    if not (hasattr(lt, "ip_filter") and hasattr(session, "set_ip_filter")):
        return
    ipf = lt.ip_filter()
    blocked_flag = int(getattr(ipf, "blocked", getattr(lt.ip_filter, "blocked", 1)))
    for start, end in _BLOCKED_IP_RANGES:
        try:
            ipf.add_rule(start, end, blocked_flag)
        except (ValueError, RuntimeError):
            continue
    session.set_ip_filter(ipf)


def _sanitize_add_params(params) -> None:
    """Defense-in-depth strip of non-public trackers/web-seeds/peers on add_torrent_params."""
    if hasattr(params, "trackers") and isinstance(params.trackers, list):
        params.trackers = [t for t in params.trackers if isinstance(t, str) and mg.is_safe_tracker_url(t)]
    if hasattr(params, "url_seeds") and isinstance(params.url_seeds, list):
        params.url_seeds = [u for u in params.url_seeds if isinstance(u, str) and mg.is_safe_web_seed_url(u)]
    if hasattr(params, "http_seeds") and isinstance(params.http_seeds, list):
        params.http_seeds = [u for u in params.http_seeds if isinstance(u, str) and mg.is_safe_web_seed_url(u)]
    if hasattr(params, "peers") and isinstance(params.peers, list):
        params.peers = []


def _is_pad_file(storage, index: int, parts: list[str], lt=None) -> bool:
    """Prefer libtorrent's actual pad-file flag over path substring matching."""
    if hasattr(storage, "file_flags"):
        pad_flag = getattr(storage, "flag_pad_file", None)
        if pad_flag is None and lt is not None:
            pad_flag = getattr(getattr(lt, "file_storage", None), "flag_pad_file", None)
            if pad_flag is None:
                pad_flag = getattr(getattr(lt, "file_flags_t", None), "flag_pad_file", None)
        if pad_flag is None:
            pad_flag = 1  # libtorrent file_storage::flag_pad_file = 1 << 0
        flags = int(storage.file_flags(index))
        sym_flag = getattr(storage, "flag_symlink", None)
        if sym_flag is None and lt is not None:
            sym_flag = getattr(getattr(lt, "file_storage", None), "flag_symlink", None)
            if sym_flag is None:
                sym_flag = getattr(getattr(lt, "file_flags_t", None), "flag_symlink", None)
        if sym_flag is None:
            sym_flag = 8  # libtorrent file_storage::flag_symlink = 1 << 3
        if flags & int(sym_flag):
            raise ValueError("symlinks in torrents are not allowed")
        return bool(flags & int(pad_flag))
    if hasattr(storage, "pad_file_at"):
        return bool(storage.pad_file_at(index))
    # Fallback only for minimal unit-test stubs lacking file_flags/pad_file_at: strict BEP-47 numeric pad path.
    return len(parts) >= 2 and parts[-2] == ".pad" and parts[-1].isdigit()


def load_libtorrent():
    try:
        import libtorrent
    except ImportError:
        return None
    return libtorrent


def _lock(db_path: str):
    """Exclusive worker lock; returns the open file, or None if a worker holds it."""
    handle = open(db_path + ".worker.lock", "a+b")
    try:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:
        try:
            import msvcrt

            handle.seek(0)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            handle.close()
            return None
        except ImportError:
            pass
    except OSError:
        handle.close()
        return None
    return handle


def worker_alive(db_path: str) -> bool:
    handle = _lock(db_path)
    if handle is None:
        return True
    handle.close()
    return False


def ensure_worker(db_path: str) -> bool:
    """Start the background worker if needed. False when there is no engine."""
    if load_libtorrent() is None:
        return False
    if worker_alive(db_path):
        return True
    try:
        popen_kwargs: dict = {"stdin": subprocess.DEVNULL, "close_fds": True}
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
            )
        else:
            popen_kwargs["start_new_session"] = True
        with open(db_path + ".worker.log", "ab") as log:
            subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), db_path],
                stdout=log, stderr=log, **popen_kwargs)
    except OSError:
        return False
    return True


def torrent_files(info, lt=None) -> list:
    storage = info.layout() if hasattr(info, "layout") else info.files()
    out = []
    for index in range(storage.num_files()):
        path = storage.file_path(index).replace("\\", "/")
        parts = path.split("/")
        safe = mg.safe_relpath(parts)
        pad = _is_pad_file(storage, index, parts, lt=lt)
        out.append({"index": index, "path": safe,
                    "size_bytes": storage.file_size(index), "sha256": "", "pad": pad})
    return out


class Worker:
    def __init__(self, con, lt, session=None):
        self.con, self.lt = con, lt
        self.session = session or lt.session({"user_agent": "RockoTorrent/0.1"})
        _configure_ip_filter(self.session, lt)
        self.handles: dict = {}  # torrent_id -> {handle, base, ready, last}
        self._applied = None

    def apply_settings(self, settings: dict) -> None:
        pack = {
            "download_rate_limit": settings["max_download_kbps"] * 1024,
            "upload_rate_limit": settings["max_upload_kbps"] * 1024,
            "enable_dht": bool(settings["enable_dht"]),
            "enable_lsd": False,
            "apply_ip_filter_to_trackers": True,
            # Avoid libtorrent 2.x mmap_disk_io caching 10s of GB of model files into VM RAM.
            "disk_write_mode": 0,
            "disk_io_write_mode": 2,
            "disk_io_read_mode": 2,
        }
        if pack != self._applied:
            self.session.apply_settings(pack)
            self._applied = pack

    def _add(self, row: dict) -> dict:
        lt = self.lt
        blob = self.con.execute(
            "SELECT torrent_blob FROM torrents WHERE id=?", (row["torrent_id"],)).fetchone()[0]
        if blob:
            blob = mg.sanitize_torrent_blob(blob)
            if hasattr(lt, "load_torrent_buffer"):
                params = lt.load_torrent_buffer(blob)
            else:
                params = lt.add_torrent_params()
                params.ti = lt.torrent_info(lt.bdecode(blob))
        else:
            canonical_magnet = mg.parse_magnet(row["magnet"])["magnet"]
            params = lt.parse_magnet_uri(canonical_magnet)
        _sanitize_add_params(params)
        dest = paths.resolve_destination(row["destination_dir"])
        dest.mkdir(parents=True, exist_ok=True)
        params.save_path = str(dest)
        # upload_mode: fetch metadata but write no pieces until file paths are checked.
        params.flags |= lt.torrent_flags.upload_mode
        params.flags &= ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
        entry = {"handle": self.session.add_torrent(params), "ready": False, "last": time.monotonic(),
                 "base": row.get("uploaded_bytes", 0)}
        self.handles[row["torrent_id"]] = entry
        return entry

    def _prepare(self, row: dict, entry: dict) -> list:
        """Once metadata exists: check every path, apply the selection, allow writes."""
        handle = entry["handle"]
        files = torrent_files(handle.torrent_file(), lt=self.lt)
        for item in files:
            if not item["pad"]:
                paths.child(Path(row["destination_dir"]), item["path"])
        # selected_files uses the preview's numbering, which skips padding files (and, without a
        # .torrent, follows the repo manifest's order). Storage indices differ, so match by path.
        preview = {f["path"]: f["index"] for f in row.get("files") or []}
        kept, priorities, unlisted = [], [], len(preview)
        selected = row.get("selected_files") or []
        for item in files:
            if item.pop("pad"):
                priorities.append(0)
                continue
            path = item["path"]
            index = preview.get(path, preview.get(path.split("/", 1)[-1]))
            if index is None:
                index, unlisted = unlisted, unlisted + 1
            kept.append({**item, "index": index})
            priorities.append(4 if (not selected or index in selected) else 0)
        if not kept:
            raise ValueError("torrent has no downloadable files")
        if selected and not any(priorities):
            raise ValueError("none of the selected files are in this torrent")
        handle.prioritize_files(priorities)
        handle.unset_flags(self.lt.torrent_flags.upload_mode)
        entry["ready"] = True
        for item in kept:
            item["sha256"] = verify.expected_hash(item["path"], row.get("hashes") or {})
        return kept

    def _drop(self, torrent_id: str) -> None:
        entry = self.handles.pop(torrent_id, None)
        if entry:
            self.session.remove_torrent(entry["handle"])

    def _remove(self, row: dict) -> None:
        self._drop(row["torrent_id"])
        if row.get("delete_files"):
            verify.delete_files(row["destination_dir"], row.get("files") or [])
        with db.tx(self.con):
            self.con.execute("DELETE FROM torrents WHERE id=?", (row["torrent_id"],))
            db.bump(self.con)

    def _idle(self, row: dict, status: str) -> None:
        entry = self.handles.get(row["torrent_id"])
        if entry:
            entry["handle"].pause()
            entry["last"] = None
        if (
            row.get("status") != status
            or row.get("download_bps")
            or row.get("upload_bps")
            or row.get("peers")
            or row.get("seeds")
        ):
            self._save(row, {"status": status, "download_bps": 0, "upload_bps": 0, "peers": 0, "seeds": 0})

    def _save(self, row: dict, changes: dict) -> None:
        with db.tx(self.con):
            db.update_stats(self.con, row["torrent_id"], changes)

    def tick(self) -> bool:
        """One pass over the queue. True while there is live work."""
        settings = db.settings(self.con)
        self.apply_settings(settings)
        slots, busy = settings["max_active_downloads"], False
        for row in db.torrents(self.con):
            try:
                if row["desired"] == "removed":
                    self._remove(row)
                    continue
                complete = bool(row.get("complete"))
                recheck = row.get("verify_requested", 0) > row.get("verify_done", 0)
                stop = complete and seeding.should_stop(
                    row["seeding_policy"], row.get("uploaded_bytes", 0), row.get("wanted_bytes", 0),
                    row["target_ratio"], row.get("seed_seconds", 0), row["max_seed_minutes"])
                if recheck and row["desired"] != "paused":
                    pass  # rechecking is allowed even when stopped or in error
                elif row["desired"] == "paused":
                    self._idle(row, "paused")
                    continue
                elif row.get("status") == "error":
                    self._idle(row, "error")
                    continue
                elif stop or row["desired"] == "stopped":
                    self._idle(row, "completed" if complete else "stopped")
                    continue
                if not complete:
                    if slots <= 0:
                        self._idle(row, "queued")
                        continue
                    slots -= 1
                busy = True
                self._step(row, recheck)
            except sqlite3.OperationalError:
                # Transient SQLite lock contention under heavy I/O: keep handle alive and retry next tick.
                busy = True
            except Exception as exc:  # one bad torrent must not stop the rest
                self._drop(row["torrent_id"])
                try:
                    was_error = row.get("status") == "error"
                    self._save(row, {"status": "error", "error": mg.sanitize_text(str(exc), max_len=200),
                                     "download_bps": 0, "upload_bps": 0,
                                     "verify_done": row.get("verify_requested", 0)})
                    if not was_error:
                        db.touch_host_app_state(self.con)
                except sqlite3.OperationalError:
                    pass
        return busy

    def _step(self, row: dict, recheck: bool) -> None:
        entry = self.handles.get(row["torrent_id"]) or self._add(row)
        handle = entry["handle"]
        handle.resume()
        status = handle.status()
        now = time.monotonic()
        prev_last = entry.get("last")
        elapsed = (now - prev_last) if prev_last is not None else 0.0
        entry["last"] = now
        if status.errc.value():
            raise RuntimeError(status.errc.message())
        if not status.has_metadata:
            self._save(row, {"status": "metadata", "peers": status.num_peers, "error": ""})
            return
        changes: dict = {"error": ""}
        if not entry["ready"]:
            row["files"] = changes["files"] = self._prepare(row, entry)
            self._save(row, {**changes, "status": "downloading"})
            return
        if recheck and not entry.get("rechecking"):
            entry["rechecking"] = True
            handle.force_recheck()
            self._save(row, {"status": "verifying"})
            return
        if str(status.state).startswith("checking"):
            self._save(row, {"status": "verifying", "progress": round(status.progress * 100, 2)})
            return
        complete = bool(row.get("complete"))
        if recheck:
            entry["rechecking"] = False
            changes["verify_done"] = row["verify_requested"]
            complete = False  # re-judge from what the recheck found
        uploaded = entry["base"] + status.total_payload_upload
        changes.update(
            progress=round(status.progress * 100, 2), downloaded_bytes=status.total_wanted_done,
            wanted_bytes=status.total_wanted, uploaded_bytes=uploaded,
            download_bps=status.download_rate, upload_bps=status.upload_rate,
            peers=status.num_peers, seeds=status.num_seeds,
            ratio=seeding.ratio(uploaded, status.total_wanted))
        just_finished = False
        if status.is_finished and not complete:
            just_finished = True
            sha = verify.verify_files(row["destination_dir"], row.get("files") or [],
                                      row.get("selected_files") or [])
            verify.evict_downloaded_files(row["destination_dir"], row.get("files") or [],
                                          row.get("selected_files") or [])
            changes.update(sha256_status=sha, complete=sha != "failed")
            if sha == "failed":
                handle.pause()
                changes.update(status="error", error="SHA-256 mismatch against the published manifest")
            else:
                changes["status"] = "seeding"
                if seeding.should_stop(row["seeding_policy"], uploaded, status.total_wanted,
                                       row["target_ratio"], row.get("seed_seconds", 0),
                                       row["max_seed_minutes"]):
                    handle.pause()
                    changes.update(status="completed", download_bps=0, upload_bps=0)
        elif status.is_finished:
            changes.update(status="seeding", seed_seconds=row.get("seed_seconds", 0) + elapsed)
        else:
            changes.update(status="downloading", complete=False)
        self._save(row, changes)
        if just_finished:
            db.touch_host_app_state(self.con)


def main(db_path: str) -> int:
    lock = _lock(db_path)
    if lock is None:
        return 0
    try:
        lt = load_libtorrent()
        if lt is None:
            return 0
        con = db.connect(db_path)
        try:
            worker, idle_since = Worker(con, lt), time.monotonic()
            while time.monotonic() - idle_since < IDLE_EXIT:
                if worker.tick():
                    idle_since = time.monotonic()
                time.sleep(1)
        finally:
            con.close()
        return 0
    finally:
        lock.close()


if __name__ == "__main__":
    os.umask(0o022)
    sys.exit(main(sys.argv[1]))
