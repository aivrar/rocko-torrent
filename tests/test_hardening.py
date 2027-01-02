"""Hardening & host-sync regression tests for Rocko Torrent (v0.1.8)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP / "src"))

import connectors  # noqa: E402
import db  # noqa: E402
import engine  # noqa: E402
import magnet as mg  # noqa: E402
import main  # noqa: E402
import paths  # noqa: E402
import verify  # noqa: E402

HASH = "a" * 40
MAGNET = f"magnet:?xt=urn:btih:{HASH}&dn=Hardening+Model"


class HardeningTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name).resolve()
        self.state = self.tmp_path / "state"
        self.drive = self.tmp_path / "e"
        self.data_dir = self.tmp_path / "data"
        self.state.mkdir()
        self.drive.mkdir()
        self.data_dir.mkdir()
        self.host_db = self.data_dir / "app.sqlite3"
        for target, attr, value in (
            (paths, "STATE_ROOT", self.state),
            (paths, "E_ROOT", self.drive),
            (engine, "load_libtorrent", lambda: None),
        ):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _invoke(self, tool: str, args: dict | None = None, **ctx_extra) -> dict:
        ctx = {"db_path": str(self.host_db), "read_only": False, **ctx_extra}
        return main.invoke(tool, args or {}, ctx)

    def _read_host_row(self) -> dict:
        con = sqlite3.connect(str(self.host_db))
        try:
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT * FROM app_state WHERE id = 1").fetchone()
            self.assertIsNotNone(row)
            return dict(row)
        finally:
            con.close()

    def test_every_mutating_tool_bumps_host_app_state_without_clobbering_columns(self):
        # Seed a pre-existing host app.sqlite3 row with sentinel host columns.
        hcon = sqlite3.connect(str(self.host_db))
        try:
            hcon.executescript(db._HOST_APP_STATE_SCHEMA)
            hcon.execute(
                "INSERT INTO app_state (id, state_json, state_revision, updated_at_ns, "
                "last_actor_kind, last_actor_id, last_actor_label, last_tool) "
                "VALUES (1, ?, 10, 1000, 'agent', 'agent-7', 'Rocko', 'host_seed')",
                ('{"sentinel":true}',),
            )
            hcon.commit()
        finally:
            hcon.close()

        prev_rev = 10
        prev_ts = 1000

        def assert_bumped():
            nonlocal prev_rev, prev_ts
            row = self._read_host_row()
            self.assertGreater(row["state_revision"], prev_rev)
            self.assertGreater(row["updated_at_ns"], prev_ts)
            self.assertEqual(row["state_json"], '{"sentinel":true}')
            self.assertEqual(row["last_actor_kind"], "agent")
            self.assertEqual(row["last_actor_id"], "agent-7")
            self.assertEqual(row["last_actor_label"], "Rocko")
            self.assertEqual(row["last_tool"], "host_seed")
            prev_rev = row["state_revision"]
            prev_ts = row["updated_at_ns"]

        # 1. torrent_add
        added = self._invoke("torrent_add", {"source_type": "magnet", "value": MAGNET, "category": "model"})
        self.assertTrue(added["ok"], added)
        tid = added["torrent_id"]
        assert_bumped()

        # 2. torrent_control: pause, resume, set_policy, verify_hashes, remove
        for action, extra in (
            ("pause", {}),
            ("resume", {}),
            ("set_policy", {"seeding_policy": "seed_until_ratio", "target_ratio": 1.5}),
            ("verify_hashes", {}),
            ("remove", {"delete_files": False}),
        ):
            res = self._invoke("torrent_control", {"torrent_id": tid, "action": action, **extra})
            self.assertTrue(res["ok"], (action, res))
            assert_bumped()

        # 3. settings_save
        saved = self._invoke("settings_save", {"expected_revision": 0, "max_active_downloads": 4})
        self.assertTrue(saved["ok"], saved)
        assert_bumped()

        # 4. feed_save & feed_delete
        feed = self._invoke("feed_save", {"name": "Public RSS", "kind": "rss", "url": "https://example.org/rss.xml"})
        self.assertTrue(feed["ok"], feed)
        assert_bumped()

        deleted = self._invoke("feed_delete", {"feed_id": feed["feed_id"], "expected_revision": feed["revision"]})
        self.assertTrue(deleted["ok"], deleted)
        assert_bumped()

        # Read-only tools must NOT bump state_revision.
        for ro_tool in ("runtime_status", "settings_get", "feed_list", "torrent_list"):
            res = self._invoke(ro_tool, {})
            self.assertTrue(res["ok"], (ro_tool, res))
            self.assertEqual(self._read_host_row()["state_revision"], prev_rev)

    def test_host_app_state_created_when_missing_and_data_dir_fallback(self):
        # Neither app.sqlite3 nor db_path exists yet; pass data_dir only.
        self.assertFalse(self.host_db.exists())
        res = main.invoke(
            "settings_save",
            {"expected_revision": 0, "enable_dht": False},
            {"data_dir": str(self.data_dir), "read_only": False},
        )
        self.assertTrue(res["ok"], res)
        self.assertTrue(self.host_db.is_file())
        row = self._read_host_row()
        self.assertEqual(row["state_revision"], 1)
        self.assertEqual(row["state_json"], "{}")

        # Best-effort: corrupt host DB or OSError must NEVER break mutating tools.
        self.host_db.write_bytes(b"not a valid sqlite database file")
        res2 = self._invoke("settings_save", {"expected_revision": 1, "enable_dht": True})
        self.assertTrue(res2["ok"], res2)

    def test_no_os_kill_in_src(self):
        for py in (APP / "src").glob("*.py"):
            text = py.read_text("utf-8")
            self.assertIsNone(re.search(r"\bos\.kill\b", text), f"os.kill found in {py.name}")

    def test_ansi_and_control_char_stripping_on_external_text(self):
        evil_magnet = (
            f"magnet:?xt=urn:btih:{HASH}"
            "&dn=%1b%5b31mPwned%1b%5b0m%00%07%1b%5d0%3btitle%07Model"
        )
        parsed = mg.parse_magnet(evil_magnet)
        self.assertNotIn("\x1b", parsed["name"])
        self.assertNotIn("\x00", parsed["name"])
        self.assertNotIn("\x07", parsed["name"])
        self.assertIn("Pwned", parsed["name"])
        self.assertIn("Model", parsed["name"])

        # Catalog search result sanitization
        res = connectors._result(
            "custom_feeds",
            "\x1b[32mGreen\x1b[0m\r\nTitle\x7f\x9b",
            summary="\x1b]0;osc\x07Safe\x00Summary",
            quants=["\x1b[1mQ4_K_M\x1b[0m"],
        )
        self.assertEqual(res["title"], "Green Title")
        self.assertEqual(res["summary"], "Safe Summary")
        self.assertEqual(res["quants"], ["Q4_K_M"])

    def test_fit_enforces_40kib_budget_for_both_ascii_and_utf8(self):
        big_utf8 = {
            "ok": True,
            "items": [{"name": "模型🚀" * 100} for _ in range(200)],
        }
        fitted = main._fit(big_utf8)
        self.assertTrue(fitted["ok"])
        self.assertLessEqual(len(json.dumps(fitted, ensure_ascii=True).encode("utf-8")), 40 * 1024)
        self.assertLessEqual(len(json.dumps(fitted, ensure_ascii=False).encode("utf-8")), 40 * 1024)

        huge_str = {"ok": True, "path": "x" * 60_000}
        fitted_str = main._fit(huge_str)
        self.assertTrue(fitted_str["ok"])
        self.assertLessEqual(len(json.dumps(fitted_str).encode("utf-8")), 40 * 1024)

    def test_posix_fadvise_eviction_and_stale_temp_cleanup(self):
        calls = []

        def fake_fadvise(fd, offset, length, advice):
            calls.append((fd, offset, length, advice))

        big_file = self.drive / "big_shard.bin"
        big_file.write_bytes(b"0" * (4 << 20))
        with mock.patch.object(os, "posix_fadvise", fake_fadvise, create=True), \
                mock.patch.object(os, "POSIX_FADV_DONTNEED", 4, create=True):
            verify.evict_downloaded_files(str(self.drive), [{"index": 0, "path": "big_shard.bin"}], [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1:], (0, 0, 4))

        # Stale temp / rate files (>24h) are pruned; fresh files remain.
        cache_dir = self.tmp_path / "cache"
        cache_dir.mkdir()
        stale_tmp = cache_dir / "abc.123.tmp"
        fresh_tmp = cache_dir / "def.456.tmp"
        stale_rate = cache_dir / "rate-example.org"
        stale_tmp.write_bytes(b"old")
        fresh_tmp.write_bytes(b"new")
        stale_rate.write_bytes(b"")
        old_time = time.time() - (25 * 3600)
        os.utime(stale_tmp, (old_time, old_time))
        os.utime(stale_rate, (old_time, old_time))

        pruned = connectors.prune_stale_temp_files(cache_dir)
        self.assertEqual(pruned, 2)
        self.assertFalse(stale_tmp.exists())
        self.assertFalse(stale_rate.exists())
        self.assertTrue(fresh_tmp.exists())


if __name__ == "__main__":
    unittest.main()
