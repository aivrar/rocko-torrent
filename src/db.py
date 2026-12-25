"""SQLite state: torrents, settings, feeds and revisions."""
from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3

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


def connect(path: str, read_only: bool = False) -> sqlite3.Connection:
    if read_only:
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10, isolation_level=None)
            con.execute("SELECT 1 FROM torrents LIMIT 1")
        except sqlite3.OperationalError:  # nothing saved yet
            if con is not None:
                con.close()
            con = sqlite3.connect(":memory:", isolation_level=None)
            con.executescript(SCHEMA)
    else:
        con = sqlite3.connect(path, timeout=10, isolation_level=None)
        con.executescript(SCHEMA)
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


def bump(con, key: str = "revision") -> int:
    value = get_meta(con, key, 0) + 1
    set_meta(con, key, value)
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
