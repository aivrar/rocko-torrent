"""Offline tests: no network, no libtorrent, no real /var/lib or E: access.

Plain unittest, so both ``python -m unittest discover`` and pytest collect it.
"""
from __future__ import annotations

import base64
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP / "src"))

import bencode  # noqa: E402
import connectors  # noqa: E402
import db  # noqa: E402
import engine  # noqa: E402
import magnet as mg  # noqa: E402
import main  # noqa: E402
import paths  # noqa: E402
import seeding  # noqa: E402
import verify  # noqa: E402

MANIFEST = json.loads((APP / "rocko-app.json").read_text("utf-8"))
TOOLS = {t["name"]: t for t in MANIFEST["tools"]}
NAMES = ["runtime_status", "preflight", "search_catalogs", "lookup_pirateface", "parse_torrent",
         "torrent_add", "torrent_list", "torrent_control", "settings_get", "settings_save",
         "feed_list", "feed_save", "feed_delete", "gguf_safety_scan", "bundle_verify"]
HASH = "a" * 40
MAGNET = f"magnet:?xt=urn:btih:{HASH}&dn=Demo+Model&tr=udp%3A%2F%2Ft.example%3A80&ws=https%3A%2F%2Fw.example%2F"


def conform(value, schema):
    kinds = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int,
             "number": (int, float)}
    assert isinstance(value, kinds[schema["type"]]), (value, schema)
    if "enum" in schema:
        assert value in schema["enum"]
    if schema["type"] == "array":
        for item in value:
            conform(item, schema["items"])
    if schema["type"] == "object":
        assert set(value) <= set(schema["properties"]), set(value) - set(schema["properties"])
        assert set(schema.get("required", [])) <= set(value)
        for key, item in value.items():
            conform(item, schema["properties"][key])


def make_torrent(name="demo", files=(("model.safetensors", b"weights"),), extra=None):
    info = {"name": name, "piece length": 16384, "pieces": b"x" * 20,
            "files": [{"length": len(data), "path": path.split("/")} for path, data in files]}
    info.update(extra or {})
    return bencode.encode({"announce": "udp://tracker.example:80", "info": info,
                           "url-list": "https://seed.example/"})


def b64(data):
    return base64.b64encode(data).decode()


def no_network(*args, **kwargs):
    raise AssertionError("tests must stay offline")


class SandboxTestCase(unittest.TestCase):
    """Every test gets fresh state and E: roots, no libtorrent and no network."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name).resolve()
        state, drive = self.tmp_path / "state", self.tmp_path / "e"
        state.mkdir()
        drive.mkdir()
        self.sandbox = SimpleNamespace(state=state, drive=drive, db=str(self.tmp_path / "rocko.sqlite"))
        self.patch(paths, "STATE_ROOT", state)
        self.patch(paths, "E_ROOT", drive)
        self.patch(engine, "load_libtorrent", lambda: None)
        self.patch(connectors, "http_get", no_network)
        self.patch(connectors, "relay_events", no_network)

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, tool, args=None, read_only=False):
        result = main.invoke(tool, args or {}, {"db_path": self.sandbox.db, "read_only": read_only})
        conform(result, TOOLS[tool]["output_schema"])
        assert len(json.dumps(result)) < 40 * 1024
        return result

    def add(self, **extra):
        return self.call("torrent_add", {"source_type": "magnet", "value": MAGNET, "category": "model", **extra})


# --- manifest and UI contract -------------------------------------------------

def _walk(schema, depth=1):
    assert depth <= 6
    assert set(schema) <= {"type", "properties", "required", "additionalProperties", "items",
                           "maxItems", "maxLength", "minimum", "maximum", "enum", "description"}
    assert isinstance(schema["type"], str)
    if schema["type"] == "object":
        assert schema["additionalProperties"] is False
        for child in schema["properties"].values():
            _walk(child, depth + 1)
    if schema["type"] == "array":
        _walk(schema["items"], depth + 1)


class ContractTests(unittest.TestCase):
    def test_manifest_contract(self):
        assert [t["name"] for t in MANIFEST["tools"]] == NAMES
        assert (MANIFEST["schema_version"], MANIFEST["app_id"], MANIFEST["version"], MANIFEST["tier"]) == (
            1, "rocko-torrent", "0.1.7", 2)
        assert MANIFEST["isolate_from_shared"] is True and MANIFEST["uses_rocko_components"] == []
        assert MANIFEST["permissions"] == ["data.read", "data.write", "workspace.read", "network"]
        assert MANIFEST["source"] == {"kind": "local"}
        assert MANIFEST["python"]["requirements"] == ["libtorrent==2.1.3", "websockets==15.0.1"]
        assert MANIFEST["python"]["version"] == "3.13.2" and MANIFEST["python"]["allow_source_builds"] is False
        for tool in MANIFEST["tools"]:
            assert len(tool["description"]) <= 300
            assert set(tool["permissions"]) <= set(MANIFEST["permissions"])
            for key in ("input_schema", "output_schema"):
                _walk(tool[key])
                assert len(json.dumps(tool[key])) <= 8192

    def test_manifest_loads_in_agent_rocko(self):
        try:
            contracts = importlib.import_module("agent_rocko.rocko_apps_contracts")
        except ImportError:
            self.skipTest("Agent Rocko is not installed here")
        assert contracts.load_manifest_file(APP / "rocko-app.json")

    @unittest.skipUnless((APP / "ui" / "app.js").exists(), "UI is built separately")
    def test_ui_contract(self):
        html = (APP / "ui" / "index.html").read_text("utf-8")
        scripts = "".join(p.read_text("utf-8") for p in (APP / "ui").glob("*.js"))
        for label in ("Discover", "Add Torrent", "Queue", "Settings"):
            assert label in html
        assert "rocko-app-bridge" in scripts
        for banned in (r"localStorage", r"sessionStorage", r"document\.cookie", r"\bfetch\(", r"XMLHttpRequest"):
            assert not re.search(banned, scripts + html), banned
        for name in NAMES:
            assert re.search(rf"\b{name}\b", scripts), name


# --- parsing ------------------------------------------------------------------

class ParsingTests(unittest.TestCase):
    def test_bencode_roundtrip_and_rejects_bad_input(self):
        value = {b"a": [1, -2, b"x"], b"b": {b"c": 0}}
        assert bencode.decode(bencode.encode(value)) == value
        for bad in (b"i01e", b"i-0e", b"5:ab", b"l", b"d1:ae", b"i1ei2e", b"l" * 500 + b"e" * 500):
            with self.assertRaises(bencode.BencodeError):
                bencode.decode(bad)

    def test_magnet_v1_base32_and_v2(self):
        parsed = mg.parse_magnet(MAGNET)
        assert parsed["infohash"] == HASH and parsed["name"] == "Demo Model" and not parsed["is_v2"]
        assert parsed["trackers"] == ["udp://t.example:80"] and parsed["web_seeds"] == ["https://w.example/"]
        encoded = base64.b32encode(bytes.fromhex(HASH)).decode()
        assert mg.parse_magnet(f"magnet:?xt=urn:btih:{encoded}")["infohash"] == HASH
        v2 = mg.parse_magnet("magnet:?xt=urn:btmh:1220" + "b" * 64)
        assert v2["is_v2"] and v2["infohash"] == "b" * 64
        with self.assertRaises(mg.SourceError):
            mg.parse_magnet("magnet:?dn=none")

    def test_torrent_v1_v2_and_traversal(self):
        data = make_torrent()
        parsed = mg.parse_torrent_bytes(data)
        assert parsed["infohash"] == hashlib.sha1(bencode.raw_value(data, b"info")).hexdigest()
        assert parsed["files"][0]["path"] == "demo/model.safetensors"
        assert parsed["suggested_category"] == "model" and parsed["total_size_bytes"] == 7
        tree = {"name": "v2", "meta version": 2, "piece length": 16384,
                "file tree": {"a.bin": {"": {"length": 3}}, "d": {"b.bin": {"": {"length": 4}}}}}
        v2 = mg.parse_torrent_bytes(bencode.encode({"info": tree}))
        assert v2["is_v2"] and len(v2["infohash"]) == 64
        assert [f["path"] for f in v2["files"]] == ["v2/a.bin", "v2/d/b.bin"]
        for path in ("../evil", "a/../../evil", "C:/evil"):
            with self.assertRaises(mg.SourceError):
                mg.parse_torrent_bytes(make_torrent(files=((path, b"x"),)))


# --- path guards --------------------------------------------------------------

class PathGuardTests(SandboxTestCase):
    def test_control_characters_are_refused(self):
        for char in ("\0", "\n", "\r", "\t", "\x01", "\x1f", "\x7f"):
            for raw in (f"E:\\media{char}film", f"{paths.E_ROOT}/a{char}b", f"{char}E:\\media", f"E:\\media{char}"):
                with self.subTest(raw=raw), self.assertRaises(paths.PathError):
                    paths.resolve_destination(raw)
            with self.subTest(char=char), self.assertRaises(mg.SourceError):
                mg.safe_relpath(["demo", f"a{char}b"])

    def test_destination_guards(self):
        assert paths.resolve_destination(r"E:\media\films") == self.sandbox.drive / "media" / "films"
        assert paths.resolve_destination("E:/media") == self.sandbox.drive / "media"
        assert paths.resolve_destination(str(self.sandbox.state / "models" / "lora")).name == "lora"
        for bad in (r"C:\Windows", "D:/x", "/mnt/c/Users", "/etc", "relative/dir", "", "E:foo",
                    str(self.sandbox.drive / ".." / "x"), str(self.sandbox.state / "components"),
                    str(self.sandbox.state / "apps" / "other")):
            with self.assertRaises(paths.PathError):
                paths.resolve_destination(bad)
        outside = self.tmp_path / "outside"
        outside.mkdir()
        try:
            (self.sandbox.drive / "link").symlink_to(outside)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                return
            raise
        with self.assertRaises(paths.PathError):
            paths.resolve_destination(str(self.sandbox.drive / "link" / "x"))
        with self.assertRaises(paths.PathError):
            paths.child(self.sandbox.drive, "link/file")

    def test_delete_only_torrent_files(self):
        base = self.sandbox.drive / "dl"
        (base / "demo").mkdir(parents=True)
        (base / "demo" / "a").write_bytes(b"1")
        (base / "keep").write_bytes(b"2")
        assert verify.delete_files(str(base), [{"path": "demo/a"}, {"path": "../x"}]) == 1
        assert (base / "keep").exists() and not (base / "demo").exists()


# --- add, queue, controls -----------------------------------------------------

class QueueTests(SandboxTestCase):
    def test_graceful_degradation(self):
        status = self.call("runtime_status")
        assert status["ok"] and not status["ready"] and "libtorrent" in status["missing"] and status["steps"]
        check = self.call("preflight", {"category": "model", "source_input": MAGNET})
        assert check["ok"] and not check["ready"] and check["free_bytes"] > 0
        assert [i["level"] for i in check["issues"] if "libtorrent" in i["message"]] == ["warning"]
        assert not any(i["level"] == "error" for i in check["issues"])  # the UI still lets it queue
        added = self.add()
        assert added["ok"] and added["status"] == "queued" and added["engine_started"] is False
        assert self.call("torrent_list")["engine_ready"] is False

    def check_category_routing(self, category, tail):
        added = self.add(category=category)
        assert added["destination_dir"] == str(self.sandbox.state / tail / "demo-model")
        assert added["seeding_policy"] == "download_only"

    def test_direct_magnet_add_routes_model(self):
        self.check_category_routing("model", "models/torrents")

    def test_direct_magnet_add_routes_dataset(self):
        self.check_category_routing("dataset", "models/hf_datasets")

    def test_direct_magnet_add_routes_media(self):
        self.check_category_routing("media", "apps/rocko-torrent/data/downloads/media")

    def test_direct_magnet_add_routes_files(self):
        self.check_category_routing("files", "apps/rocko-torrent/data/downloads/files")

    def check_category_preset(self, category, preset):
        wrong = self.add(category=category, destination_preset="lora")
        assert wrong["error"]["code"] == "torrent.bad_destination"
        added = self.add(category=category, destination_preset=preset)
        assert added["ok"], added

    def test_ui_preset_dataset_is_accepted(self):
        self.check_category_preset("dataset", "hf_datasets")

    def test_ui_preset_media_is_accepted(self):
        self.check_category_preset("media", "media")

    def test_ui_preset_files_is_accepted(self):
        self.check_category_preset("files", "downloads")

    def test_direct_torrent_file_url_and_repo_add(self):
        data = make_torrent()
        added = self.call("torrent_add", {"source_type": "torrent_base64", "value": b64(data), "category": "files",
                                          "destination_dir": r"E:\dl", "start_immediately": False})
        assert added["status"] == "paused" and added["destination_dir"] == str(self.sandbox.drive / "dl" / "demo")
        assert self.add()["ok"]
        assert self.add()["error"]["code"] == "torrent.duplicate"
        other = make_torrent(files=(("other.bin", b"1234"),))
        self.patch(connectors, "http_get", lambda url, **kw: other)
        second = self.call("torrent_add", {"source_type": "torrent_url", "value": "https://x.example/a.torrent",
                                           "category": "files", "destination_dir": r"E:\dl"})
        assert second["destination_dir"] != added["destination_dir"]  # never share a folder
        lookup = {"magnet": "magnet:?xt=urn:btih:" + "c" * 40, "files": [{"path": "w.gguf", "sha256": "d" * 64}]}
        self.patch(connectors, "http_get", lambda url, **kw: json.dumps(lookup).encode())
        parsed = self.call("parse_torrent", {"source_type": "repo", "value": "author/model"})
        assert parsed["files"][0]["sha256"] == "d" * 64 and parsed["suggested_category"] == "model"
        repo = self.call("torrent_add", {"source_type": "pirateface", "value": "pirateface://author/model",
                                         "category": "model"})
        assert repo["ok"] and repo["infohash"] == "c" * 40

    def test_add_rejects_bad_input(self):
        assert self.add(destination_dir=r"C:\x")["error"]["code"] == "torrent.bad_destination"
        assert self.add(surprise=1)["error"]["code"] == "torrent.bad_field"
        assert self.add(category="nope")["error"]["code"] == "torrent.bad_field"
        assert self.call("torrent_add", {"source_type": "magnet", "value": MAGNET, "category": "files"},
                         read_only=True)["error"]["code"] == "torrent.read_only"

    def test_controls_revisions_and_remove(self):
        tid = self.add()["torrent_id"]
        paused = self.call("torrent_control", {"torrent_id": tid, "action": "pause", "expected_revision": 1})
        assert paused["status"] == "paused" and paused["revision"] == 2
        stale = self.call("torrent_control", {"torrent_id": tid, "action": "resume", "expected_revision": 1})
        assert stale["error"] == {"code": "torrent.revision_conflict", "current_revision": 2,
                                  "message": stale["error"]["message"]}
        assert self.call("torrent_control", {"torrent_id": tid, "action": "stop_seeding"})["error"]["code"] == \
            "torrent.not_complete"
        policy = self.call("torrent_control", {"torrent_id": tid, "action": "set_policy",
                                               "seeding_policy": "seed_until_ratio", "target_ratio": 2})
        assert policy["seeding_policy"] == "seed_until_ratio"
        assert self.call("torrent_control", {"torrent_id": tid, "action": "remove"})["removed"]
        assert self.call("torrent_list")["total"] == 0

    def test_settings_revisions(self):
        start = self.call("settings_get", read_only=True)
        assert start["settings"]["default_seeding_policy"] == "download_only"
        saved = self.call("settings_save", {"expected_revision": 0, "default_seeding_policy": "seed_forever"})
        assert saved["revision"] == 1
        assert self.call("settings_save", {"expected_revision": 0})["error"]["current_revision"] == 1
        assert self.add()["seeding_policy"] == "seed_forever"
        assert not self.call("settings_save", {"expected_revision": 1, "custom_media_dir": r"C:\m"})["ok"]

    def test_list_reply_is_bounded(self):
        for number in range(100):
            add_args = {"source_type": "magnet", "category": "files",
                        "value": f"magnet:?xt=urn:btih:{number:040x}&dn=" + "n" * 200}
            assert self.call("torrent_add", add_args)["ok"]
        listed = self.call("torrent_list", {"limit": 100})
        assert listed["total"] == 100 and 0 < len(listed["torrents"]) < 100


# --- seeding and engine (fake libtorrent) -------------------------------------

class PolicyTests(unittest.TestCase):
    def test_policy_decisions(self):
        assert seeding.should_stop("download_only", 0, 10, 1, 0, 0)
        assert not seeding.should_stop("seed_until_ratio", 9, 10, 1.0, 10, 0)
        assert seeding.should_stop("seed_until_ratio", 10, 10, 1.0, 10, 0)
        assert seeding.should_stop("seed_until_ratio", 0, 10, 1.0, 120, 2)
        assert not seeding.should_stop("seed_forever", 10**9, 10, 1.0, 10**9, 1)


class Handle:
    def __init__(self, params):
        self.params, self.paused, self.finished, self.uploaded = params, False, False, 0
        self.name = "demo/model.safetensors"

    def status(self):
        return SimpleNamespace(
            errc=SimpleNamespace(value=lambda: 0), has_metadata=True, state="downloading",
            progress=1.0 if self.finished else 0.5, is_finished=self.finished, total_wanted=7,
            total_wanted_done=7 if self.finished else 3, total_payload_upload=self.uploaded,
            download_rate=5, upload_rate=1, num_peers=2, num_seeds=1)

    def torrent_file(self):
        storage = SimpleNamespace(num_files=lambda: 1, file_path=lambda i: self.name,
                                  file_size=lambda i: 7)
        return SimpleNamespace(files=lambda: storage)

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    def unset_flags(self, flags):
        self.params.flags &= ~flags

    def prioritize_files(self, priorities):
        self.priorities = priorities


class Session:
    def __init__(self):
        self.handles, self.settings = [], {}

    def apply_settings(self, pack):
        self.settings.update(pack)

    def add_torrent(self, params):
        self.handles.append(Handle(params))
        return self.handles[-1]

    def remove_torrent(self, handle):
        self.handles.remove(handle)


FAKE_LT = SimpleNamespace(
    torrent_flags=SimpleNamespace(upload_mode=1, auto_managed=2, paused=4),
    parse_magnet_uri=lambda uri: SimpleNamespace(flags=6))


class EngineTests(SandboxTestCase):
    def start(self, **args):
        tid = self.add(**args)["torrent_id"]
        con = db.connect(self.sandbox.db)
        self.addCleanup(con.close)
        worker = engine.Worker(con, FAKE_LT, Session())
        worker.tick()
        worker.tick()
        return tid, worker, worker.session.handles[0]

    def row(self):
        return self.call("torrent_list")["torrents"][0]

    def test_download_only_stops_at_100(self):
        _, worker, handle = self.start()
        assert handle.params.flags == 0
        handle.finished = True
        worker.tick()
        assert handle.paused
        worker.tick()
        assert handle.paused and self.row()["progress"] == 100

    def test_seed_until_ratio_stops_at_ratio(self):
        _, worker, handle = self.start(seeding_policy="seed_until_ratio", target_ratio=2)
        handle.finished = True
        worker.tick()
        handle.uploaded = 7
        worker.tick()
        assert not handle.paused
        handle.uploaded = 14
        worker.tick()
        worker.tick()
        assert handle.paused

    def test_seed_forever_then_stop_and_delete(self):
        tid, worker, handle = self.start(seeding_policy="seed_forever")
        handle.finished, handle.uploaded = True, 700
        worker.tick()
        worker.tick()
        assert not handle.paused
        self.call("torrent_control", {"torrent_id": tid, "action": "stop_seeding"})
        worker.tick()
        assert handle.paused
        self.call("torrent_control", {"torrent_id": tid, "action": "remove", "delete_files": True})
        assert self.call("torrent_list")["total"] == 0

    def test_engine_refuses_symlink_escape_before_writing(self):
        dest = Path(self.add()["destination_dir"])
        dest.mkdir(parents=True)
        try:
            (dest / "demo").symlink_to(self.tmp_path)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("symlinks unavailable on Windows without developer mode")
            raise
        con = db.connect(self.sandbox.db)
        self.addCleanup(con.close)
        worker = engine.Worker(con, FAKE_LT, Session())
        worker.tick()
        worker.tick()
        assert not worker.session.handles
        assert db.torrents(con)[0]["status"] == "error"

    def run_padded(self, source_type, value, names, selected):
        """Add, then let the engine see a torrent with a padding file between a and b."""
        storage = SimpleNamespace(num_files=lambda: len(names), file_path=names.__getitem__,
                                  file_size=lambda i: 7)
        self.patch(Handle, "torrent_file", lambda handle: SimpleNamespace(files=lambda: storage))
        lt = SimpleNamespace(**vars(FAKE_LT), load_torrent_buffer=lambda blob: SimpleNamespace(flags=6))
        added = self.call("torrent_add", {"source_type": source_type, "value": value, "category": "model",
                                          "selected_files": selected})
        assert added["ok"], added
        con = db.connect(self.sandbox.db)
        self.addCleanup(con.close)
        worker = engine.Worker(con, lt, Session())
        worker.tick()
        worker.tick()
        files = db.torrents(con)[0]["files"]
        return worker.session.handles[0].priorities, {f["path"]: f["index"] for f in files}

    def test_selection_skips_padding_files(self):
        data = make_torrent(files=(("a", b"1"), (".pad/9", b"000"), ("b", b"2")))
        info = bencode.decode(data)[b"info"]
        info[b"files"][1][b"attr"] = b"p"
        data = bencode.encode({"info": info})
        parsed = self.call("parse_torrent", {"source_type": "torrent_base64", "value": b64(data)})
        assert [(f["index"], f["path"]) for f in parsed["files"]] == [(0, "demo/a"), (1, "demo/b")]
        bad = self.add(source_type="torrent_base64", value=b64(data), selected_files=[2])
        assert bad["error"]["code"] == "torrent.bad_field"
        priorities, files = self.run_padded("torrent_base64", b64(data), ["demo/a", "demo/.pad/9", "demo/b"], [1])
        assert priorities == [0, 0, 4] and files == {"demo/a": 0, "demo/b": 1}

    def test_selection_follows_manifest_order_without_a_torrent(self):
        lookup = {"infohash": "c" * 40, "files": [{"path": "b.gguf"}, {"path": "a.gguf"}]}
        self.patch(connectors, "http_get", lambda url, **kw: json.dumps(lookup).encode())
        priorities, files = self.run_padded("pirateface", "author/model", ["model/a.gguf", "model/b.gguf"], [0])
        assert priorities == [0, 4] and files == {"model/a.gguf": 1, "model/b.gguf": 0}

    def test_sha256_verification(self):
        base = self.sandbox.drive / "v"
        (base / "demo").mkdir(parents=True)
        (base / "demo" / "w").write_bytes(b"abc")
        item = {"index": 0, "path": "demo/w", "sha256": hashlib.sha256(b"abc").hexdigest()}
        assert verify.verify_files(str(base), [item], []) == "verified"
        assert verify.verify_files(str(base), [{**item, "sha256": "0" * 64}], []) == "failed"
        assert verify.verify_files(str(base), [{**item, "sha256": ""}], []) == "not_available"


# --- connectors, cache, feeds ---------------------------------------------------

RSS = b"""<rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel><item>
<title>Linux ISO</title><size>100</size><category>Dataset</category>
<infohash>%s</infohash><link>https://x.example/page</link>
<enclosure url="https://x.example/linux.torrent" type="application/x-bittorrent" length="100"/>
<torznab:attr name="seeders" value="5"/></item></channel></rss>""" % HASH.encode()


def fake_web(url, **kwargs):
    if url.startswith(connectors.HF):
        return json.dumps([{"id": "author/linux-model"}]).encode()
    if url.startswith(connectors.PIRATEFACE):
        return json.dumps({"repoId": "author/linux-model", "infohash": "e" * 40, "seeders": 9,
                           "files": [{"path": "a.gguf", "sha256": "f" * 64}], "quants": ["Q4"]}).encode()
    if url.startswith(connectors.ARCHIVE):
        return json.dumps({"response": {"docs": [{"identifier": "linux-cd", "title": "Linux CD"}]}}).encode()
    return RSS


class ConnectorTests(SandboxTestCase):
    def test_search_all_sources_with_cache(self):
        seen = []
        self.patch(connectors, "http_get", lambda url, **kw: seen.append(url) or fake_web(url))
        self.patch(connectors, "relay_events", lambda q, n: [
                   {"tags": [["x", "1" * 40], ["title", "linux nostr"], ["file", "a.iso", "5"]]}])
        assert self.call("feed_save", {"name": "f", "kind": "rss", "url": "https://x.example/rss"})["ok"]
        found = self.call("search_catalogs", {"query": "linux"})
        assert found["ok"] and all(s["ok"] for s in found["source_status"]), found["source_status"]
        assert {r["source"] for r in found["results"]} >= {"pirateface", "nostrface", "academictorrents", "archive"}
        count = len(seen)
        again = self.call("search_catalogs", {"query": "linux"})
        assert len(seen) == count and any(s["cached"] for s in again["source_status"])
        assert self.call("lookup_pirateface", {"repo": "author/linux-model"})["quants"] == ["Q4"]

    def test_one_failing_source_does_not_fail_search(self):
        def flaky(url, **kwargs):
            if url.startswith(connectors.ARCHIVE):
                raise connectors.FetchError("archive.org returned HTTP 503", 503)
            return RSS

        self.patch(connectors, "http_get", flaky)
        found = self.call("search_catalogs", {"query": "linux", "sources": ["archive", "academictorrents"]})
        assert [s["ok"] for s in found["source_status"]] == [False, True] and found["results"]

    def test_torznab_key_is_never_returned(self):
        feed = self.call("feed_save", {"name": "p", "kind": "torznab", "url": "http://127.0.0.1:9696/api",
                                       "api_key": "sekret", "allow_localhost": True})
        body = RSS.replace(b"https://x.example/linux.torrent", b"http://127.0.0.1:9696/download?apikey=sekret")
        self.patch(connectors, "http_get", lambda url, **kw: body)
        found = self.call("search_catalogs", {"query": "linux", "sources": ["custom_feeds"]})
        listed = self.call("feed_list")
        assert listed["feeds"][0]["has_api_key"] and "sekret" not in json.dumps([found, listed])
        moved = self.call("feed_save", {"feed_id": feed["feed_id"], "name": "p", "kind": "torznab",
                                        "url": "https://evil.example/api"})
        assert not moved["ok"]
        assert self.call("feed_delete", {"feed_id": feed["feed_id"], "expected_revision": 1})["deleted"]

    def test_private_addresses_are_refused(self):
        for address in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:10.0.0.1"):
            with self.subTest(address=address):
                self.patch(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", (address, 80))])
                with self.assertRaises(connectors.FetchError):
                    connectors._address("host.example", 80, False)

    def test_unsafe_xml_is_refused(self):
        with self.assertRaises(connectors.FetchError):
            connectors.parse_xml(b'<!DOCTYPE a [<!ENTITY x "y">]><a>&x;</a>')


class GGUFSafetyTests(SandboxTestCase):
    def test_gguf_safety_scan_clean_suspicious_and_bad_header(self):
        folder = self.sandbox.drive / "models"
        folder.mkdir()
        path = folder / "model.gguf"
        path.write_bytes(b"GGUF" + __import__("struct").pack("<IQQ", 3, 0, 1) +
                         __import__("struct").pack("<Q", len(b"general.name")) + b"general.name" +
                         __import__("struct").pack("<I", 8) + __import__("struct").pack("<Q", 4) + b"safe")
        result = self.call("gguf_safety_scan", {"path": str(path)})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "clean")
        path.write_bytes(b"GGUF" + __import__("struct").pack("<IQQ", 3, 0, 1) +
                         __import__("struct").pack("<Q", len(b"tokenizer.chat_template")) + b"tokenizer.chat_template" +
                         __import__("struct").pack("<I", 8) + __import__("struct").pack("<Q", 8) + b"{{7*7}}x")
        result = self.call("gguf_safety_scan", {"path": str(path)})
        self.assertEqual(result["status"], "suspicious")
        self.assertIn("chat_template_expression", result["findings"])
        path.write_bytes(b"NOPE")
        self.assertEqual(self.call("gguf_safety_scan", {"path": str(path)})["status"], "rejected")
        outside = self.tmp_path / "outside.gguf"
        outside.write_bytes(b"NOPE")
        self.assertFalse(self.call("gguf_safety_scan", {"path": str(outside)})["ok"])

    def test_gguf_safety_scan_allows_benign_chat_template_and_large_vocab(self):
        import struct
        folder = self.sandbox.drive / "models"
        folder.mkdir(exist_ok=True)
        path = folder / "clean_large.gguf"
        tpl = b"{% for m in messages %}{{ m.content }}{% endfor %}"
        tok_item = b"{{tok}}"
        buf = bytearray(b"GGUF" + struct.pack("<IQQ", 3, 0, 2))
        buf += struct.pack("<Q", len(b"tokenizer.chat_template")) + b"tokenizer.chat_template"
        buf += struct.pack("<IQ", 8, len(tpl)) + tpl
        buf += struct.pack("<Q", len(b"tokenizer.ggml.tokens")) + b"tokenizer.ggml.tokens"
        buf += struct.pack("<IIQ", 9, 8, 2)
        for _ in range(2):
            buf += struct.pack("<Q", len(tok_item)) + tok_item
        path.write_bytes(bytes(buf))
        result = self.call("gguf_safety_scan", {"path": str(path)})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "clean")
        self.assertEqual(result["findings"], [])

    def test_pirateface_quants_infers_quant_names_from_files(self):
        raw = {
            "repoId": "unsloth/Qwen4-35B-A3B-GGUF",
            "infohash": "1" * 40,
            "seeders": 60,
            "files": [{"path": "UD-Q4_K_XL/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf", "sha256": "a" * 64}],
            "quants": [
                {"quant": "abc123", "files": [{"path": "UD-Q6_K_XL/Qwen4-35B-A3B-UD-Q6_K_XL-00001-of-00002.gguf"}]},
                {"quant": "def456", "files": [{"path": "BF16/Qwen4-35B-A3B-BF16-00001-of-00003.gguf"}]},
            ],
        }
        self.patch(connectors, "http_get", lambda url, **kw: json.dumps(raw).encode())
        res = self.call("lookup_pirateface", {"repo": "unsloth/Qwen4-35B-A3B-GGUF"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["quants"], ["UD-Q6_K_XL", "BF16"])

    def test_app_sqlite3_separates_into_torrents_sqlite3_and_migrates(self):
        legacy = self.tmp_path / "app.sqlite3"
        con = db.sqlite3.connect(str(legacy))
        con.executescript(db.SCHEMA)
        con.execute("INSERT INTO meta (key, value) VALUES (?, ?)", ("revision", "7"))
        con.commit()
        con.close()
        resolved = db.resolve_db_path(str(legacy))
        self.assertTrue(resolved.endswith("torrents.sqlite3"))
        migrated = db.connect(str(legacy), read_only=False)
        try:
            self.assertEqual(db.get_meta(migrated, "revision", 0), 7)
        finally:
            migrated.close()
        self.assertTrue((self.tmp_path / "torrents.sqlite3").is_file())




if __name__ == "__main__":
    unittest.main()
