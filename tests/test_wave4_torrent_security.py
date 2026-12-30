"""Wave-4 security and reliability regression tests for Rocko Torrent."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.request

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP / "src"))

import bencode  # noqa: E402
import connectors  # noqa: E402
import db  # noqa: E402
import engine  # noqa: E402
import gguf_safety  # noqa: E402
import magnet as mg  # noqa: E402
import main  # noqa: E402
import paths  # noqa: E402
import service  # noqa: E402

MANIFEST = json.loads((APP / "rocko-app.json").read_text("utf-8"))
TOOLS = {t["name"]: t for t in MANIFEST["tools"]}
HASH = "1" * 40


def _make_gguf(kv_pairs: list[tuple[str, int, bytes]]) -> bytes:
    buf = bytearray(b"GGUF" + struct.pack("<IQQ", 3, 0, len(kv_pairs)))
    for key, kind, raw_val in kv_pairs:
        kb = key.encode("utf-8")
        buf += struct.pack("<Q", len(kb)) + kb + struct.pack("<I", kind) + raw_val
    return bytes(buf)


def _gguf_str(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("<Q", len(raw)) + raw


def _make_torrent(files=(("model.gguf", b"1234"),), top_extra=None, info_extra=None) -> bytes:
    info = {
        "name": "demo",
        "piece length": 16384,
        "pieces": b"x" * 20,
        "files": [{"length": len(data), "path": path.split("/")} for path, data in files],
    }
    info.update(info_extra or {})
    top = {"info": info}
    top.update(top_extra or {})
    return bencode.encode(top)


class TorrentSecuritySandbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name).resolve()
        self.state = self.tmp_path / "state"
        self.drive = self.tmp_path / "e"
        self.state.mkdir()
        self.drive.mkdir()
        self.db_path = str(self.tmp_path / "rocko.sqlite")
        self.patch(paths, "STATE_ROOT", self.state)
        self.patch(paths, "E_ROOT", self.drive)
        self.patch(engine, "load_libtorrent", lambda: None)
        self.patch(connectors, "http_get", self._no_net)
        self.patch(connectors, "relay_events", self._no_net)

    @staticmethod
    def _no_net(*args, **kwargs):
        raise AssertionError("offline test must not make real network calls")

    def patch(self, target, name, value):
        p = mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def call(self, tool, args=None, read_only=False):
        return main.invoke(tool, args or {}, {"db_path": self.db_path, "read_only": read_only})


class Defect1MagnetTorrentSSRFTests(TorrentSecuritySandbox):
    def test_parse_magnet_reconstructs_canonical_uri_and_drops_ssrf_params(self):
        malicious = (
            f"magnet:?xt=urn:btih:{HASH}"
            "&dn=Legit+Model"
            "&xs=http%3A%2F%2F127.0.0.1%3A10190%2Fsecret.torrent"
            "&x.pe=127.0.0.1%3A10190"
            "&as=http%3A%2F%2F169.254.169.254%2Flatest%2Fmeta-data"
            "&tr=http%3A%2F%2F127.0.0.1%3A10190%2Fannounce"
            "&tr=http%3A%2F%2Flocalhost%3A8080%2Fannounce"
            "&tr=udp%3A%2F%2F10.0.0.1%3A6969"
            "&tr=http%3A%2F%2F192.168.1.1%2Fannounce"
            "&tr=http%3A%2F%2F169.254.169.254%2Fannounce"
            "&tr=http%3A%2F%2F0.0.0.0%2Fannounce"
            "&tr=http%3A%2F%2F%5B%3A%3A1%5D%3A8080%2Fannounce"
            "&tr=http%3A%2F%2F0x7f000001%2Fannounce"
            "&tr=http%3A%2F%2F2130706433%2Fannounce"
            "&tr=http%3A%2F%2F0177.0.0.1%2Fannounce"
            "&tr=http%3A%2F%2F127.1%2Fannounce"
            "&tr=http%3A%2F%2Fmetadata.google.internal%2Fannounce"
            "&tr=file%3A%2F%2F%2Fetc%2Fpasswd"
            "&tr=udp%3A%2F%2Ftracker.opentrackr.org%3A1337%2Fannounce"
            "&tr=https%3A%2F%2F93.184.216.34%2Fannounce"
            "&ws=http%3A%2F%2F127.0.0.1%3A10190%2F"
            "&ws=http%3A%2F%2F10.1.2.3%2F"
            "&ws=https%3A%2F%2Fcdn.example.org%2Ffiles%2F"
        )
        parsed = mg.parse_magnet(malicious)
        self.assertEqual(parsed["infohash"], HASH)
        self.assertEqual(
            parsed["trackers"],
            ["udp://tracker.opentrackr.org:1337/announce", "https://93.184.216.34/announce"],
        )
        self.assertEqual(parsed["web_seeds"], ["https://cdn.example.org/files/"])
        canon = parsed["magnet"]
        self.assertTrue(canon.startswith(f"magnet:?xt=urn:btih:{HASH}&dn=Legit%20Model"))
        for banned in ("xs=", "x.pe=", "as=", "ws=", "127.0.0.1", "10190", "169.254", "10.0.0.1", "192.168", "localhost", "0.0.0.0", "0x7f", "2130706433", "0177", "internal", "file"):
            self.assertNotIn(banned, canon)
        self.assertIn("tracker.opentrackr.org", canon)

    def test_torrent_blob_sanitization_strips_private_urls_and_preserves_infohash(self):
        raw = _make_torrent(
            top_extra={
                "announce": "http://127.0.0.1:10190/announce",
                "announce-list": [
                    ["http://10.0.0.1/a", "http://169.254.169.254/b"],
                    ["udp://tracker.example:80", "http://[::1]:9000/c"],
                ],
                "url-list": ["http://192.168.0.1/seed/", "https://public.example/seed/"],
                "httpseeds": ["http://127.0.0.1:8080/seed"],
                "nodes": [["127.0.0.1", 6881], ["10.0.0.2", 6881], ["8.8.8.8", 6881]],
            }
        )
        orig_hash = hashlib.sha1(bencode.raw_value(raw, b"info")).hexdigest()
        parsed = mg.parse_torrent_bytes(raw)
        self.assertEqual(parsed["infohash"], orig_hash)
        self.assertEqual(parsed["trackers"], ["udp://tracker.example:80"])
        self.assertEqual(parsed["web_seeds"], ["https://public.example/seed/"])

        sanitized = mg.sanitize_torrent_blob(raw)
        san_hash = hashlib.sha1(bencode.raw_value(sanitized, b"info")).hexdigest()
        self.assertEqual(san_hash, orig_hash)
        top = bencode.decode(sanitized)
        self.assertNotIn(b"announce", top)
        self.assertEqual(top[b"announce-list"], [[b"udp://tracker.example:80"]])
        self.assertEqual(top[b"url-list"], [b"https://public.example/seed/"])
        self.assertNotIn(b"httpseeds", top)
        self.assertEqual(top[b"nodes"], [[b"8.8.8.8", 6881]])

    def test_worker_configures_ip_filter_and_sanitizes_before_libtorrent(self):
        rules = []

        class FakeIPFilter:
            blocked = 1

            def add_rule(self, first, last, flags):
                rules.append((first, last, flags))

        seen_blobs = []
        seen_magnets = []

        class FakeHandle:
            def __init__(self, params):
                self.params = params

            def resume(self):
                pass

            def status(self):
                return SimpleNamespace(errc=SimpleNamespace(value=lambda: 0), has_metadata=False, num_peers=0)

        class FakeSession:
            def __init__(self):
                self.ip_filter = None
                self.settings = {}
                self.handles = []

            def set_ip_filter(self, ipf):
                self.ip_filter = ipf

            def apply_settings(self, pack):
                self.settings.update(pack)

            def add_torrent(self, params):
                h = FakeHandle(params)
                self.handles.append(h)
                return h

        def fake_load_buffer(blob):
            seen_blobs.append(blob)
            return SimpleNamespace(flags=6, trackers=["http://127.0.0.1/a", "udp://t.example:80"], url_seeds=["http://10.0.0.1/"])

        def fake_parse_magnet(uri):
            seen_magnets.append(uri)
            return SimpleNamespace(flags=6, trackers=[], url_seeds=[])

        fake_lt = SimpleNamespace(
            ip_filter=FakeIPFilter,
            torrent_flags=SimpleNamespace(upload_mode=1, auto_managed=2, paused=4),
            load_torrent_buffer=fake_load_buffer,
            parse_magnet_uri=fake_parse_magnet,
        )

        con = db.connect(self.db_path)
        self.addCleanup(con.close)
        session = FakeSession()
        worker = engine.Worker(con, fake_lt, session)

        # Verify IP filter configured and covers loopback, link-local, unspecified, RFC1918
        self.assertIsNotNone(session.ip_filter)
        rule_pairs = {(a, b) for a, b, _ in rules}
        for required in (
            ("0.0.0.0", "0.255.255.255"),
            ("10.0.0.0", "10.255.255.255"),
            ("127.0.0.0", "127.255.255.255"),
            ("169.254.0.0", "169.254.255.255"),
            ("172.16.0.0", "172.31.255.255"),
            ("192.168.0.0", "192.168.255.255"),
            ("::", "::1"),
        ):
            self.assertIn(required, rule_pairs)

        # Insert pre-existing tainted DB rows to verify worker re-sanitizes at _add time
        tainted_blob = _make_torrent(top_extra={"announce": "http://127.0.0.1:10190/announce"})
        tainted_mag = f"magnet:?xt=urn:btih:{'2' * 40}&xs=http://127.0.0.1:10190/a&x.pe=127.0.0.1:10190&tr=http://10.0.0.1/a"
        with db.tx(con):
            con.execute(
                "INSERT INTO torrents (id, infohash, category, revision, added_ns, data, stats, torrent_blob) VALUES (?,?,?,?,?,?,?,?)",
                ("tor-b1", "a" * 40, "files", 1, 1, json.dumps({
                    "name": "b1", "desired": "active", "magnet": "", "hashes": {}, "selected_files": [],
                    "seeding_policy": "download_only", "target_ratio": 1.0, "max_seed_minutes": 0,
                    "destination_dir": str(self.drive / "b1"),
                }), json.dumps({"status": "queued", "files": []}), tainted_blob),
            )
            con.execute(
                "INSERT INTO torrents (id, infohash, category, revision, added_ns, data, stats, torrent_blob) VALUES (?,?,?,?,?,?,?,?)",
                ("tor-m1", "2" * 40, "files", 1, 2, json.dumps({
                    "name": "m1", "desired": "active", "magnet": tainted_mag, "hashes": {}, "selected_files": [],
                    "seeding_policy": "download_only", "target_ratio": 1.0, "max_seed_minutes": 0,
                    "destination_dir": str(self.drive / "m1"),
                }), json.dumps({"status": "queued", "files": []}), None),
            )

        worker.tick()
        self.assertTrue(session.settings["apply_ip_filter_to_trackers"])
        self.assertFalse(session.settings["enable_lsd"])
        self.assertEqual(len(seen_blobs), 1)
        self.assertNotIn(b"announce", bencode.decode(seen_blobs[0]))
        self.assertEqual(len(seen_magnets), 1)
        self.assertNotIn("xs=", seen_magnets[0])
        self.assertNotIn("x.pe=", seen_magnets[0])
        self.assertNotIn("10.0.0.1", seen_magnets[0])
        # Defense-in-depth params stripping
        self.assertEqual(session.handles[0].params.trackers, ["udp://t.example:80"])
        self.assertEqual(session.handles[0].params.url_seeds, [])


class Defect2LocalhostAndRedirectTests(TorrentSecuritySandbox):
    def test_feed_save_allow_localhost_blocks_arbitrary_ports_including_10190(self):
        for bad_url in (
            "http://127.0.0.1:10190/api",
            "http://localhost:10190/v1/secrets",
            "http://[::1]:10190/api",
            "http://127.0.0.1:8080/api",
            "http://127.0.0.1:6379/",
            "http://127.0.0.2:9696/api",
            "http://169.254.169.254/latest",
        ):
            with self.subTest(url=bad_url):
                res = self.call("feed_save", {
                    "name": "bad", "kind": "torznab", "url": bad_url, "allow_localhost": True,
                })
                self.assertFalse(res["ok"], res)
                self.assertEqual(res["error"]["code"], "torrent.bad_field")

        # Allowed default local indexer ports pass
        for good_url in ("http://127.0.0.1:9696/api", "http://localhost:9117/api", "http://[::1]:5075/api"):
            with self.subTest(url=good_url):
                res = self.call("feed_save", {
                    "name": "ok", "kind": "torznab", "url": good_url, "allow_localhost": True,
                })
                self.assertTrue(res["ok"], res)

        # Env allowlist extends safe ports but NEVER unlocks Agent Rocko's 10190
        with mock.patch.dict(os.environ, {"ROCKO_TORRENT_LOCALHOST_PORTS": "10190,19696"}):
            ok_env = self.call("feed_save", {
                "name": "env-ok", "kind": "torznab", "url": "http://127.0.0.1:19696/api", "allow_localhost": True,
            })
            self.assertTrue(ok_env["ok"], ok_env)
            blocked_10190 = self.call("feed_save", {
                "name": "still-blocked", "kind": "torznab", "url": "http://127.0.0.1:10190/api", "allow_localhost": True,
            })
            self.assertFalse(blocked_10190["ok"])

        # Direct _address check also blocks 10190 even when allow_localhost=True
        self.patch(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("127.0.0.1", 10190))])
        with self.assertRaises(connectors.FetchError):
            connectors._address("127.0.0.1", 10190, True)

    def test_safe_redirect_blocks_cross_origin_when_credentials_attached(self):
        opener = connectors._handlers(
            allow_localhost=False,
            initial_origin=("https", "indexer.example", 443),
            has_credentials=True,
        )
        redirect_handler = next(h for h in opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler))
        req = urllib.request.Request("https://indexer.example/api?t=search&apikey=topsecret")

        self.patch(socket, "getaddrinfo", lambda host, port, **kw: [(0, 0, 0, "", ("93.184.216.34", port))])

        # Cross-host redirect must be refused
        with self.assertRaises(connectors.FetchError) as ctx:
            redirect_handler.redirect_request(
                req, None, 302, "Found", {}, "https://attacker.example/steal?apikey=topsecret"
            )
        self.assertIn("cross-origin", str(ctx.exception))

        # Cross-port redirect must also be refused
        with self.assertRaises(connectors.FetchError):
            redirect_handler.redirect_request(
                req, None, 302, "Found", {}, "https://indexer.example:8443/api"
            )

        # Same-origin redirect is still allowed
        next_req = redirect_handler.redirect_request(
            req, None, 302, "Found", {}, "/v2/api?t=search"
        )
        self.assertEqual(next_req.full_url, "https://indexer.example/v2/api?t=search")

    def test_search_feed_and_fetch_torrent_mark_credentialed_requests(self):
        seen_kwargs = []

        def fake_get(url, **kw):
            seen_kwargs.append((url, kw))
            return b"<rss><channel></channel></rss>"

        self.patch(connectors, "http_get", fake_get)
        res = self.call("feed_save", {
            "name": "prowlarr", "kind": "torznab", "url": "http://127.0.0.1:9696/api",
            "api_key": "mysecretkey", "allow_localhost": True,
        })
        self.assertTrue(res["ok"], res)
        self.call("search_catalogs", {"query": "llama", "sources": ["custom_feeds"]})
        self.assertEqual(len(seen_kwargs), 1)
        self.assertTrue(seen_kwargs[0][1].get("has_credentials"))

        con = db.connect(self.db_path)
        self.addCleanup(con.close)
        env = service.Env(con, self.tmp_path, self.db_path, False)
        service._fetch_torrent(env, f"http://127.0.0.1:9696/dl?apikey={{apikey:{res['feed_id']}}}")
        self.assertEqual(len(seen_kwargs), 2)
        self.assertTrue(seen_kwargs[1][1].get("has_credentials"))


class Defect3PadFlagAndGGUFScanTests(TorrentSecuritySandbox):
    def test_pad_flag_checked_instead_of_substring_and_prioritize_always_called(self):
        names = ["demo/.pad/payload.gguf", "demo/.pad/0001", "demo/weights.gguf"]
        # File 0 is a REAL file disguised in /.pad/ (flags=0); file 1 is an actual pad file (flags=1)
        flags_map = [0, 1, 0]
        storage = SimpleNamespace(
            flag_pad_file=1,
            num_files=lambda: len(names),
            file_path=names.__getitem__,
            file_size=lambda i: 128,
            file_flags=flags_map.__getitem__,
        )

        class FakeHandle:
            def __init__(self, params):
                self.params = params
                self.priorities = None

            def status(self):
                return SimpleNamespace(
                    errc=SimpleNamespace(value=lambda: 0), has_metadata=True, state="downloading",
                    progress=0.5, is_finished=False, total_wanted=256, total_wanted_done=128,
                    total_payload_upload=0, download_rate=0, upload_rate=0, num_peers=1, num_seeds=1,
                )

            def torrent_file(self):
                return SimpleNamespace(files=lambda: storage)

            def resume(self):
                pass

            def pause(self):
                pass

            def unset_flags(self, f):
                self.params.flags &= ~f

            def prioritize_files(self, priorities):
                self.priorities = priorities

        class FakeSession:
            def __init__(self):
                self.handles = []

            def apply_settings(self, pack):
                pass

            def add_torrent(self, params):
                h = FakeHandle(params)
                self.handles.append(h)
                return h

        fake_lt = SimpleNamespace(
            torrent_flags=SimpleNamespace(upload_mode=1, auto_managed=2, paused=4),
            parse_magnet_uri=lambda uri: SimpleNamespace(flags=6),
        )
        added = self.call("torrent_add", {
            "source_type": "magnet", "value": f"magnet:?xt=urn:btih:{HASH}&dn=PadTest", "category": "model",
        })
        self.assertTrue(added["ok"], added)
        con = db.connect(self.db_path)
        self.addCleanup(con.close)
        worker = engine.Worker(con, fake_lt, FakeSession())
        worker.tick()
        worker.tick()

        handle = worker.session.handles[0]
        # Even with empty selected_files, prioritize_files MUST have been called with pad=0 and real files=4!
        self.assertEqual(handle.priorities, [4, 0, 4])
        saved_files = [f["path"] for f in db.torrents(con)[0]["files"]]
        self.assertEqual(saved_files, ["demo/.pad/payload.gguf", "demo/weights.gguf"])

    def test_gguf_safety_scan_walks_unlisted_and_fails_closed_on_symlink_and_unreadable(self):
        added = self.call("torrent_add", {
            "source_type": "magnet", "value": f"magnet:?xt=urn:btih:{HASH}&dn=ModelScan", "category": "model",
        })
        self.assertTrue(added["ok"], added)
        tid = added["torrent_id"]
        dest = Path(added["destination_dir"])
        (dest / ".pad").mkdir(parents=True, exist_ok=True)

        # 1. Unlisted malicious GGUF hidden in .pad/ on disk MUST be discovered by walk!
        bad_gguf = _make_gguf([("tokenizer.chat_template", 8, _gguf_str("{{ ''['__cla' + 'ss__'] }}"))])
        (dest / ".pad" / "hidden.gguf").write_bytes(bad_gguf)
        con = db.connect(self.db_path)
        self.addCleanup(con.close)
        with db.tx(con):
            db.update_stats(con, tid, {"complete": True, "status": "completed", "files": []})

        res = self.call("gguf_safety_scan", {"torrent_id": tid})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "suspicious")
        self.assertEqual(res["files_scanned"], 1)
        self.assertIn("chat_template_expression", res["scans"][0]["findings"])

        # 2. Unreadable .gguf MUST be marked rejected (never silently skipped -> clean!)
        (dest / ".pad" / "hidden.gguf").unlink()
        clean_gguf = _make_gguf([("general.name", 8, _gguf_str("safe"))])
        target_gguf = dest / "broken.gguf"
        target_gguf.write_bytes(clean_gguf)
        real_open = open

        def deny_broken(path, *a, **kw):
            if Path(path) == target_gguf:
                raise PermissionError("access denied")
            return real_open(path, *a, **kw)

        with mock.patch("builtins.open", side_effect=deny_broken):
            res_unreadable = self.call("gguf_safety_scan", {"torrent_id": tid})
        self.assertTrue(res_unreadable["ok"], res_unreadable)
        self.assertEqual(res_unreadable["status"], "rejected")
        self.assertTrue(res_unreadable["suspicious"])

        # 3. Symlinked .gguf MUST be marked rejected (works on Windows without dev mode via stat mock if needed)
        sym_gguf = dest / "link.gguf"
        target_gguf.unlink()
        outside_clean = self.tmp_path / "outside_clean.gguf"
        outside_clean.write_bytes(clean_gguf)
        try:
            sym_gguf.symlink_to(outside_clean)
            res_sym = self.call("gguf_safety_scan", {"torrent_id": tid})
            self.assertEqual(res_sym["status"], "rejected")
            self.assertIn("symlinked_gguf", res_sym["scans"][0]["findings"])
            # Also direct path scan refuses symlinked .gguf pointing inside allowed folder
            inner_clean = dest / "real.gguf"
            inner_clean.write_bytes(clean_gguf)
            inner_sym = dest / "inner_link.gguf"
            inner_sym.symlink_to(inner_clean)
            direct_sym = self.call("gguf_safety_scan", {"path": str(inner_sym)})
            self.assertFalse(direct_sym["ok"])
        except OSError:
            # Windows without symlink privilege: simulate symlink via scandir entry.stat(follow_symlinks=False)
            sym_gguf.write_bytes(clean_gguf)
            fake_entry = SimpleNamespace(
                name="link.gguf",
                path=str(sym_gguf),
                stat=lambda follow_symlinks=False: os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0)),
            )

            class FakeScandir:
                def __enter__(self):
                    return iter([fake_entry])

                def __exit__(self, *args):
                    return False

            with mock.patch.object(os, "scandir", return_value=FakeScandir()):
                res_sym = self.call("gguf_safety_scan", {"torrent_id": tid})
            self.assertEqual(res_sym["status"], "rejected")
            self.assertIn("symlinked_gguf", res_sym["scans"][0]["findings"])


class Defect4ControlRemoveRaceTests(TorrentSecuritySandbox):
    def test_torrent_control_remove_survives_concurrent_worker_row_deletion(self):
        added = self.call("torrent_add", {
            "source_type": "magnet", "value": f"magnet:?xt=urn:btih:{HASH}&dn=RaceTest", "category": "files",
        })
        self.assertTrue(added["ok"], added)
        tid = added["torrent_id"]
        dest = Path(added["destination_dir"])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "file.bin").write_bytes(b"abc")

        real_torrent = db.torrent
        calls = {"n": 0}

        def racy_torrent(con, torrent_id):
            calls["n"] += 1
            # Call 1: read inside tx; Call 2: pre-commit snapshot inside tx; Call 3: after commit -> worker deleted row!
            if calls["n"] >= 3:
                con.execute("DELETE FROM torrents WHERE id=?", (torrent_id,))
                return None
            return real_torrent(con, torrent_id)

        self.patch(db, "torrent", racy_torrent)
        res = self.call("torrent_control", {"torrent_id": tid, "action": "remove", "delete_files": True})
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["removed"])
        self.assertEqual(res["status"], "removed")
        self.assertEqual(res["seeding_policy"], "download_only")
        self.assertEqual(res["sha256_status"], "not_available")


class Defect5MediumHardeningTests(TorrentSecuritySandbox):
    def test_gguf_string_cap_and_jinja_bypass_patterns(self):
        folder = self.drive / "models"
        folder.mkdir(exist_ok=True)
        path = folder / "dos.gguf"
        # Exceed MAX_COLLECTED_STRINGS on a non-vocab string array
        with mock.patch.object(gguf_safety, "MAX_COLLECTED_STRINGS", 10):
            arr = struct.pack("<IQ", 8, 12) + b"".join(_gguf_str("a") for _ in range(12))
            path.write_bytes(_make_gguf([("custom.spam", 9, arr)]))
            res = gguf_safety.scan(path)
            self.assertEqual(res["status"], "rejected")
            self.assertFalse(res["valid_gguf"])
            self.assertIn("exceeds limit", res["findings"][0])

            # Vocab arrays are NOT counted against MAX_COLLECTED_STRINGS
            path.write_bytes(_make_gguf([("tokenizer.ggml.tokens", 9, arr)]))
            res_vocab = gguf_safety.scan(path)
            self.assertEqual(res_vocab["status"], "clean")

        # Jinja bypass patterns: '+' concat, |map('attr', ...), _TemplateReference__
        for payload in (
            "{{ ''['__cla' + 'ss__'] }}",
            '{{ [x] | map("attr", "__globals__") | list }}',
            "{{ [x]|map('attr','__class__') }}",
            "{{ self._TemplateReference__context }}",
        ):
            with self.subTest(payload=payload):
                path.write_bytes(_make_gguf([("tokenizer.chat_template", 8, _gguf_str(payload))]))
                res = gguf_safety.scan(path)
                self.assertEqual(res["status"], "suspicious")
                self.assertIn("chat_template_expression", res["findings"])

        # Benign chat template with variable '+' concatenation remains clean
        benign = "{% for m in messages %}{{ '<|im_start|>' + m.role + '\\n' + m.content }}{% endfor %}"
        path.write_bytes(_make_gguf([("tokenizer.chat_template", 8, _gguf_str(benign))]))
        self.assertEqual(gguf_safety.scan(path)["status"], "clean")

    def test_bencode_raw_value_shares_single_budget(self):
        data = bencode.encode({f"k{i:02d}": [1, 2, 3, 4] for i in range(10)})
        with mock.patch.object(bencode, "MAX_ITEMS", 25):
            with self.assertRaises(bencode.BencodeError):
                bencode.raw_value(data, b"k09")

    def test_magnet_parse_torrent_requires_bytes_attr(self):
        for bad_attr in ([b"p"], {b"p": 1}, 123):
            with self.subTest(bad_attr=bad_attr):
                raw = _make_torrent(files=(("a.bin", b"1"),))
                top = bencode.decode(raw)
                top[b"info"][b"files"][0][b"attr"] = bad_attr
                with self.assertRaises(mg.SourceError):
                    mg.parse_torrent_bytes(bencode.encode(top))

    def test_destination_rechecks_collision_on_fallback(self):
        base = self.drive / "dl"
        h = "abcdef01" + "9" * 32
        (base / "demo").mkdir(parents=True)
        (base / "demo" / "user_file.txt").write_text("keep1", encoding="utf-8")
        (base / f"demo-{h[:8]}").mkdir(parents=True)
        (base / f"demo-{h[:8]}" / "user_file2.txt").write_text("keep2", encoding="utf-8")

        added = self.call("torrent_add", {
            "source_type": "magnet",
            "value": f"magnet:?xt=urn:btih:{h}&dn=demo",
            "category": "files",
            "destination_dir": str(base),
        })
        self.assertTrue(added["ok"], added)
        chosen = Path(added["destination_dir"])
        self.assertNotEqual(chosen, base / "demo")
        self.assertNotEqual(chosen, base / f"demo-{h[:8]}")
        self.assertEqual(chosen, base / f"demo-{h[:16]}")

    def test_paths_guards_sensitive_state_subdirs_even_when_state_is_under_e_root(self):
        # Put AR_STATE_ROOT directly inside E_ROOT to verify sensitive subdirs are blocked
        nested_state = self.drive / "rocko_state"
        nested_state.mkdir()
        self.patch(paths, "STATE_ROOT", nested_state)
        for forbidden in (
            nested_state,
            nested_state / "secrets",
            nested_state / "secrets" / "keys",
            nested_state / "auth",
            nested_state / "guardian-state",
            nested_state / "apps",
            nested_state / "apps" / "other-app",
            nested_state / "apps" / "rocko-torrent" / "src",
            nested_state / "config",
            nested_state / "components",
        ):
            with self.subTest(forbidden=forbidden):
                with self.assertRaises(paths.PathError):
                    paths.resolve_destination(str(forbidden))

        # Legitimate models and own downloads dirs under nested state remain allowed
        self.assertEqual(
            paths.resolve_destination(str(nested_state / "models" / "torrents")),
            nested_state / "models" / "torrents",
        )
        self.assertEqual(
            paths.resolve_destination(str(nested_state / "apps" / "rocko-torrent" / "data" / "downloads" / "media")),
            nested_state / "apps" / "rocko-torrent" / "data" / "downloads" / "media",
        )


if __name__ == "__main__":
    unittest.main()
