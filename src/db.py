"""SQLite state: torrents, settings, feeds and revisions."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS torrents (
  id TEXT PRIMARY KEY, infohash TEXT UNIQUE NOT NULL, category TEXT NOT NULL,
  revision INTEGER NOT NULL, added_ns INTEGER NOT NULL,
  data TEXT NOT NULL, stats TEXT NOT NULL, torrent_blob BLOB);
CREATE TABLE IF NOT EXISTS feeds (
  id TEXT PRIMARY KEY, revision INTEGER NOT NULL, data TEXT NOT NULL);
"""

DEFAULT_SETTINGS = {
    "default_seeding_policy": "download_only",
    "default_target_ratio": 1.0,
    "default_max_seed_minutes": 0,
    "max_download_kbps": 0,
    "max_upload_kbps": 0,
    "max_active_downloads": 3,
    "default_model_preset": "torrents",
    "custom_media_dir": "",
    "custom_files_dir": "",
    "enable_dht": True,
    "cache_ttl_seconds": 3600,
}


def resolve_db_path(host_db_path: str) -> str:
    """Keep rocko-torrent's high-frequency engine state separate from Rocko host's app.sqlite3."""
    p = Path(host_db_path)
    if p.name == "app.sqlite3":
        return str(p.with_name("torrents.sqlite3"))
    return host_db_path


def _migrate_legacy_tables(legacy_path: Path, target_con: sqlite3.Connection) -> None:
    if not legacy_path.is_file():
        return
    try:
        src = sqlite3.connect(f"file:{legacy_path}?mode=ro", uri=True, timeout=10)
    except sqlite3.OperationalError:
        return
    try:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if not ({"meta", "torrents", "feeds"} & tables):
            return
        with tx(target_con):
            if "meta" in tables:
                for key, val in src.execute("SELECT key, value FROM meta").fetchall():
                    target_con.execute("INSERT OR IGNORE INTO meta (key, value) VALUES (?,?)", (key, val))
            if "torrents" in tables:
                for row in src.execute(
                    "SELECT id, infohash, category, revision, added_ns, data, stats, torrent_blob FROM torrents"
                ).fetchall():
                    target_con.execute(
                        "INSERT OR IGNORE INTO torrents (id, infohash, category, revision, added_ns, data, stats, torrent_blob) VALUES (?,?,?,?,?,?,?,?)",
                        row,
                    )
            if "feeds" in tables:
                for row in src.execute("SELECT id, revision, data FROM feeds").fetchall():
                    target_con.execute("INSERT OR IGNORE INTO feeds (id, revision, data) VALUES (?,?,?)", row)
    except sqlite3.OperationalError:
        pass
    finally:
        src.close()


def connect(path: str, read_only: bool = False) -> sqlite3.Connection:
    legacy_path: Path | None = None
    if path != ":memory:":
        resolved = resolve_db_path(path)
        if resolved != path:
            legacy_path = Path(path)
            path = resolved
    if read_only:
        con: sqlite3.Connection | None = None
        try:
            open_target = path if Path(path).is_file() else (str(legacy_path) if legacy_path and legacy_path.is_file() else path)
            con = sqlite3.connect(f"file:{open_target}?mode=ro", uri=True, timeout=30, isolation_level=None)
            con.execute("PRAGMA busy_timeout=30000")
            con.execute("SELECT 1 FROM torrents LIMIT 1")
        except sqlite3.OperationalError:  # nothing saved yet
            if con is not None:
                con.close()
            con = sqlite3.connect(":memory:", isolation_level=None)
            con.executescript(SCHEMA)
    else:
        existed = path != ":memory:" and Path(path).is_file()
        con = sqlite3.connect(path, timeout=30, isolation_level=None)
        con.execute("PRAGMA busy_timeout=30000")
        if path != ":memory:":
            try:
                con.execute("PRAGMA journal_mode=WAL")
                con.execute("PRAGMA synchronous=NORMAL")
            except sqlite3.OperationalError:
                pass
        con.executescript(SCHEMA)
        if not existed and legacy_path is not None:
            _migrate_legacy_tables(legacy_path, con)
    con.row_factory = sqlite3.Row
    return con


@contextmanager
def tx(con: sqlite3.Connection):
    con.execute("BEGIN IMMEDIATE")
    try:
        yield con
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")


def get_meta(con, key: str, default=None):
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def set_meta(con, key: str, value) -> None:
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)", (key, json.dumps(value)))


_HOST_APP_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS app_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    state_json TEXT NOT NULL,
    state_revision INTEGER NOT NULL DEFAULT 1,
    updated_at_ns INTEGER NOT NULL,
    last_actor_kind TEXT NOT NULL DEFAULT 'system',
    last_actor_id TEXT NOT NULL DEFAULT 'host',
    last_actor_label TEXT NOT NULL DEFAULT 'Host',
    last_tool TEXT NOT NULL DEFAULT ''
)
"""


def touch_host_app_state(con_or_path) -> bool:
    """Best-effort bump of sibling host app.sqlite3 app_state.state_revision.

    Creates a host-compatible app_state table and id=1 row if absent.
    On existing host rows, updates ONLY state_revision + updated_at_ns without
    clobbering state_json, last_actor_*, or last_tool.
    """
    try:
        if isinstance(con_or_path, (str, os.PathLike)):
            raw = str(con_or_path)
            if not raw or raw == ":memory:":
                return False
            p = Path(raw)
        else:
            row = con_or_path.execute("PRAGMA database_list").fetchone()
            db_file = row[2] if row else ""
            if not db_file:
                return False
            p = Path(db_file)

        if p.name == "app.sqlite3":
            host_path = p
        elif p.name == "torrents.sqlite3":
            host_path = p.with_name("app.sqlite3")
        else:
            return False

        if not host_path.parent.exists():
            return False

        hcon = sqlite3.connect(str(host_path), timeout=5.0)
        try:
            hcon.execute("PRAGMA busy_timeout=5000")
            hcon.execute(_HOST_APP_STATE_SCHEMA)
            cols = {r[1] for r in hcon.execute("PRAGMA table_info(app_state)").fetchall()}
            if "state_revision" not in cols:
                return False
            now_ns = time.time_ns()
            if "updated_at_ns" in cols:
                cur = hcon.execute(
                    "UPDATE app_state SET state_revision = state_revision + 1, updated_at_ns = ? WHERE id = 1",
                    (now_ns,),
                )
            else:
                cur = hcon.execute(
                    "UPDATE app_state SET state_revision = state_revision + 1 WHERE id = 1"
                )
            if cur.rowcount == 0:
                if {"state_json", "state_revision", "updated_at_ns"} <= cols:
                    ins = hcon.execute(
                        "INSERT OR IGNORE INTO app_state (id, state_json, state_revision, updated_at_ns) "
                        "VALUES (1, '{}', 1, ?)",
                        (now_ns,),
                    )
                elif "updated_at_ns" in cols:
                    ins = hcon.execute(
                        "INSERT OR IGNORE INTO app_state (id, state_revision, updated_at_ns) VALUES (1, 1, ?)",
                        (now_ns,),
                    )
                else:
                    ins = hcon.execute(
                        "INSERT OR IGNORE INTO app_state (id, state_revision) VALUES (1, 1)"
                    )
                if ins.rowcount == 0:
                    if "updated_at_ns" in cols:
                        hcon.execute(
                            "UPDATE app_state SET state_revision = state_revision + 1, updated_at_ns = ? WHERE id = 1",
                            (now_ns,),
                        )
                    else:
                        hcon.execute(
                            "UPDATE app_state SET state_revision = state_revision + 1 WHERE id = 1"
                        )
            hcon.commit()
            return True
        finally:
            hcon.close()
    except (sqlite3.Error, OSError):
        return False


def _touch_host_app_state(con) -> None:
    touch_host_app_state(con)


def bump(con, key: str = "revision") -> int:
    value = get_meta(con, key, 0) + 1
    set_meta(con, key, value)
    touch_host_app_state(con)
    return value


def settings(con) -> dict:
    return {**DEFAULT_SETTINGS, **get_meta(con, "settings", {})}


def _torrent(row) -> dict:
    return {
        **json.loads(row["stats"]),
        **json.loads(row["data"]),
        "torrent_id": row["id"],
        "infohash": row["infohash"],
        "category": row["category"],
        "revision": row["revision"],
    }


def torrents(con) -> list:
    return [_torrent(r) for r in con.execute("SELECT * FROM torrents ORDER BY added_ns, id")]


def torrent(con, torrent_id: str) -> dict | None:
    row = con.execute("SELECT * FROM torrents WHERE id=?", (torrent_id,)).fetchone()
    return _torrent(row) if row else None


def _update_json(con, torrent_id: str, column: str, changes: dict) -> None:
    row = con.execute(f"SELECT {column} FROM torrents WHERE id=?", (torrent_id,)).fetchone()
    if row:
        con.execute(
            f"UPDATE torrents SET {column}=? WHERE id=?",
            (json.dumps({**json.loads(row[0]), **changes}), torrent_id),
        )


def update_data(con, torrent_id: str, changes: dict) -> int:
    """A user change: bumps the torrent and queue revisions."""
    _update_json(con, torrent_id, "data", changes)
    con.execute("UPDATE torrents SET revision=revision+1 WHERE id=?", (torrent_id,))
    bump(con)
    row = con.execute("SELECT revision FROM torrents WHERE id=?", (torrent_id,)).fetchone()
    return row[0]


def update_stats(con, torrent_id: str, changes: dict) -> None:
    """Engine progress: no revision bump, so it cannot cause user conflicts."""
    _update_json(con, torrent_id, "stats", changes)


def feeds(con) -> list:
    return [
        {**json.loads(r["data"]), "id": r["id"], "revision": r["revision"]}
        for r in con.execute("SELECT * FROM feeds ORDER BY rowid")
    ]
