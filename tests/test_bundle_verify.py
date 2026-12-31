"""Unit tests for bundle_verify (v0.1.6): shard completeness, corrupt checks, SHA-256, storage & CSP."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP / "src"))

import connectors  # noqa: E402
import db  # noqa: E402
import engine  # noqa: E402
import main  # noqa: E402
import paths  # noqa: E402

MANIFEST = json.loads((APP / "rocko-app.json").read_text("utf-8"))
TOOLS = {t["name"]: t for t in MANIFEST["tools"]}


def _valid_gguf(payload: bytes = b"") -> bytes:
    return b"GGUF" + struct.pack("<IQQ", 3, 0, 0) + payload


def _valid_safetensors(tensor_bytes: bytes = b"\x00\x01\x02\x03") -> bytes:
    hdr = json.dumps({"w": {"dtype": "U8", "shape": [len(tensor_bytes)], "data_offsets": [0, len(tensor_bytes)]}}).encode("utf-8")
    return struct.pack("<Q", len(hdr)) + hdr + tensor_bytes


def _valid_zip_bin() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("archive/data.pkl", b"weights")
    return buf.getvalue()


def _conform(value, schema):
    kinds = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int,
             "number": (int, float)}
    assert isinstance(value, kinds[schema["type"]]), (value, schema)
    if "enum" in schema:
        assert value in schema["enum"]
    if schema["type"] == "array":
        for item in value:
            _conform(item, schema["items"])
    if schema["type"] == "object":
        assert set(value) <= set(schema["properties"]), set(value) - set(schema["properties"])
        assert set(schema.get("required", [])) <= set(value)
        for key, item in value.items():
            _conform(item, schema["properties"][key])


class BundleVerifyTests(unittest.TestCase):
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
        raise AssertionError("offline test must not use network")

    def patch(self, target, name, value):
        p = mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def call(self, tool, args=None, read_only=False):
        res = main.invoke(tool, args or {}, {"db_path": self.db_path, "read_only": read_only})
        _conform(res, TOOLS[tool]["output_schema"])
        return res

    def test_complete_multi_shard_gguf_and_safetensors_bundle(self):
        folder = self.drive / "models" / "qwen4"
        folder.mkdir(parents=True)
        for idx in range(1, 5):
            (folder / f"Qwen4-35B-Q4_K_M-{idx:05d}-of-00004.gguf").write_bytes(_valid_gguf(bytes([idx]) * 16))
        (folder / "adapter-00001-of-00002.safetensors").write_bytes(_valid_safetensors(b"abcd"))
        (folder / "adapter-00002-of-00002.safetensors").write_bytes(_valid_safetensors(b"efgh"))
        (folder / "pytorch_model.bin").write_bytes(_valid_zip_bin())

        res = self.call("bundle_verify", {"path": str(folder), "min_free_gb": 0}, read_only=True)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "valid")
        self.assertTrue(res["ready"])
        self.assertTrue(res["portable_storage_ok"])
        self.assertTrue(res["disk_space_ok"])
        self.assertEqual(res["model_file_count"], 7)
        self.assertEqual(res["extension_counts"], {"gguf": 4, "safetensors": 2, "bin": 1})
        self.assertEqual(len(res["shard_sets"]), 2)
        self.assertTrue(all(s["complete"] for s in res["shard_sets"]))
        self.assertEqual(res["corrupt_files"], [])

    def test_detects_missing_shard_sequence_and_conflicting_totals(self):
        folder = self.drive / "models" / "missing-shard"
        sub = folder / "UD-Q4_K_XL"
        sub.mkdir(parents=True)
        for idx in (1, 2, 4):
            (sub / f"Model-{idx:05d}-of-00004.gguf").write_bytes(_valid_gguf())

        res = self.call("bundle_verify", {"path": str(folder), "min_free_gb": 0})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "incomplete")
        self.assertFalse(res["ready"])
        self.assertEqual(len(res["shard_sets"]), 1)
        ss = res["shard_sets"][0]
        self.assertFalse(ss["complete"])
        self.assertEqual(ss["expected_shards"], 4)
        self.assertEqual(ss["present_shards"], 3)
        self.assertEqual(ss["missing_indices"], [3])
        self.assertEqual(ss["missing_files"], ["UD-Q4_K_XL/Model-00003-of-00004.gguf"])

        # Conflicting shard totals (-00001-of-00004 vs -00002-of-00005)
        conflict = self.drive / "models" / "conflict"
        conflict.mkdir(parents=True)
        (conflict / "model-00001-of-00004.safetensors").write_bytes(_valid_safetensors())
        (conflict / "model-00002-of-00005.safetensors").write_bytes(_valid_safetensors())
        res_conf = self.call("bundle_verify", {"path": str(conflict), "min_free_gb": 0})
        self.assertEqual(res_conf["status"], "incomplete")
        self.assertFalse(res_conf["shard_sets"][0]["complete"])
        self.assertTrue(any("conflicting shard totals" in i["message"] for i in res_conf["issues"]))

    def test_detects_zero_byte_and_corrupt_headers(self):
        folder = self.drive / "models" / "corrupt"
        folder.mkdir(parents=True)
        (folder / "empty.bin").write_bytes(b"")
        (folder / "bad.gguf").write_bytes(b"NOT_A_GGUF_HEADER_AT_ALL_123456")
        # Safetensors claiming data_offsets [0, 9999] with only 2 payload bytes
        bad_st_hdr = json.dumps({"t": {"dtype": "F16", "shape": [5000], "data_offsets": [0, 9999]}}).encode("utf-8")
        (folder / "truncated.safetensors").write_bytes(struct.pack("<Q", len(bad_st_hdr)) + bad_st_hdr + b"\x00\x00")
        # Truncated PyTorch ZIP .bin
        (folder / "broken.bin").write_bytes(b"PK\x03\x04truncated_zip_without_eocd")

        res = self.call("bundle_verify", {"path": str(folder), "min_free_gb": 0})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "corrupt")
        self.assertFalse(res["ready"])
        by_path = {c["path"]: c["reasons"] for c in res["corrupt_files"]}
        self.assertEqual(by_path["empty.bin"], ["zero_byte"])
        self.assertEqual(by_path["bad.gguf"], ["invalid_gguf_magic"])
        self.assertEqual(by_path["truncated.safetensors"], ["truncated_safetensors_data"])
        self.assertEqual(by_path["broken.bin"], ["corrupt_zip_bin"])

    def test_sha256_manifest_auto_explicit_mismatch_and_torrent_id(self):
        folder = self.drive / "models" / "hashed"
        folder.mkdir(parents=True)
        b1 = _valid_gguf(b"shard1")
        b2 = _valid_gguf(b"shard2")
        (folder / "m-00001-of-00002.gguf").write_bytes(b1)
        (folder / "m-00002-of-00002.gguf").write_bytes(b2)
        h1 = hashlib.sha256(b1).hexdigest()
        h2 = hashlib.sha256(b2).hexdigest()
        (folder / "SHA256SUMS").write_text(
            f"# checksums\n{h1}  m-00001-of-00002.gguf\n{h2}  m-00002-of-00002.gguf\n",
            encoding="utf-8",
        )

        # Auto-discovered SHA256SUMS
        res_ok = self.call("bundle_verify", {"path": str(folder), "verify_sha256": True, "min_free_gb": 0})
        self.assertEqual(res_ok["status"], "valid")
        self.assertEqual(res_ok["sha256_status"], "verified")
        self.assertEqual(res_ok["sha256_checked"], 2)
        self.assertEqual(res_ok["sha256_matched"], 2)
        self.assertEqual(res_ok["sha256_source"], "SHA256SUMS")

        # Explicit JSON manifest with a wrong hash + missing file
        bad_manifest = self.drive / "models" / "bad_manifest.json"
        bad_manifest.write_text(
            json.dumps({
                "files": [
                    {"path": "m-00001-of-00002.gguf", "sha256": "0" * 64},
                    {"path": "m-00003-of-00002.gguf", "sha256": h2},
                ]
            }),
            encoding="utf-8",
        )
        res_bad = self.call(
            "bundle_verify",
            {"path": str(folder), "sha256_manifest_path": str(bad_manifest), "min_free_gb": 0},
        )
        self.assertEqual(res_bad["status"], "corrupt")
        self.assertEqual(res_bad["sha256_status"], "failed")
        self.assertEqual(res_bad["sha256_mismatched"], ["m-00001-of-00002.gguf"])
        self.assertEqual(res_bad["sha256_missing"], ["m-00003-of-00002.gguf"])

        # By torrent_id with stored PirateFace hashes
        lookup = {
            "magnet": "magnet:?xt=urn:btih:" + "9" * 40,
            "files": [
                {"path": "m-00001-of-00002.gguf", "sha256": h1},
                {"path": "m-00002-of-00002.gguf", "sha256": h2},
            ],
        }
        self.patch(connectors, "http_get", lambda url, **kw: json.dumps(lookup).encode())
        added = self.call("torrent_add", {"source_type": "pirateface", "value": "org/m", "category": "model"})
        self.assertTrue(added["ok"], added)
        dest = Path(added["destination_dir"])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "m-00001-of-00002.gguf").write_bytes(b1)
        (dest / "m-00002-of-00002.gguf").write_bytes(b2)
        res_tid = self.call("bundle_verify", {"torrent_id": added["torrent_id"], "verify_sha256": True, "min_free_gb": 0})
        self.assertTrue(res_tid["ok"], res_tid)
        self.assertEqual(res_tid["torrent_id"], added["torrent_id"])
        self.assertEqual(res_tid["status"], "valid")
        self.assertEqual(res_tid["sha256_status"], "verified")
        self.assertEqual(res_tid["sha256_source"], "torrent_manifest")

    def test_portable_storage_and_disk_space_guardrails(self):
        # C:, /mnt/c, D:, and traversal are strictly refused without touching filesystem
        for bad in (r"C:\models\demo", "/mnt/c/models/demo", r"D:\models", str(self.drive / ".." / "outside")):
            with self.subTest(bad=bad):
                res = self.call("bundle_verify", {"path": bad})
                self.assertFalse(res["ok"])
                self.assertEqual(res["error"]["code"], "torrent.bad_destination")

        # Missing both path and torrent_id rejected
        self.assertFalse(self.call("bundle_verify", {})["ok"])

        # Empty directory returns status=empty
        empty_dir = self.drive / "models" / "empty_dir"
        empty_dir.mkdir(parents=True)
        res_empty = self.call("bundle_verify", {"path": str(empty_dir), "min_free_gb": 0})
        self.assertEqual(res_empty["status"], "empty")
        self.assertFalse(res_empty["ready"])

        # Free disk space guardrail warning when min_free_gb exceeds available space
        good_dir = self.drive / "models" / "space_check"
        good_dir.mkdir(parents=True)
        (good_dir / "solo.gguf").write_bytes(_valid_gguf())
        with mock.patch("shutil.disk_usage", return_value=SimpleNamespace(total=10 << 30, used=9 << 30, free=512 << 20)):
            res_low = self.call("bundle_verify", {"path": str(good_dir), "min_free_gb": 2.0})
        self.assertTrue(res_low["ok"], res_low)
        self.assertFalse(res_low["disk_space_ok"])
        self.assertEqual(res_low["status"], "warning")
        self.assertFalse(res_low["ready"])

    def test_symlinked_model_file_refused(self):
        folder = self.drive / "models" / "sym_bundle"
        folder.mkdir(parents=True)
        sym_file = folder / "linked.gguf"
        sym_file.write_bytes(_valid_gguf())
        fake_entry = SimpleNamespace(
            name="linked.gguf",
            path=str(sym_file),
            stat=lambda follow_symlinks=False: os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0)),
        )

        class FakeScandir:
            def __enter__(self):
                return iter([fake_entry])

            def __exit__(self, *args):
                return False

        with mock.patch.object(os, "scandir", return_value=FakeScandir()):
            res = self.call("bundle_verify", {"path": str(folder), "min_free_gb": 0})
        self.assertEqual(res["status"], "corrupt")
        self.assertEqual(res["corrupt_files"][0]["reasons"], ["symlink_refused"])

    def test_header_sanity_and_bin_shard_gap(self):
        (self.drive / "bad.gguf").write_bytes(b"GGUF" + struct.pack("<IQQ", 3, 1, 0))
        (self.drive / "model-1-of-2.bin").write_bytes(_valid_zip_bin())
        (self.drive / "empty.bin").write_bytes(b"PK\x05\x06" + bytes(18))
        for name, header in {
            "deep": b"[" * 2000 + b"]" * 2000,
            "gap": b'{"x":{"dtype":"U8","shape":[1],"data_offsets":[1,2]}}',
            "overlap": b'{"a":{"dtype":"U8","shape":[2],"data_offsets":[0,2]},"b":{"dtype":"U8","shape":[1],"data_offsets":[1,2]}}',
            "invalid": b'{"x":{"data_offsets":[0,2]}}',
        }.items():
            (self.drive / (name + ".safetensors")).write_bytes(struct.pack("<Q", len(header)) + header + b"ab")
        res = self.call("bundle_verify", {"path": str(self.drive)}, read_only=True)
        self.assertEqual(res["status"], "corrupt")
        self.assertEqual(len(res["corrupt_files"]), 6)
        self.assertEqual(res["shard_sets"][0]["missing_indices"], [2])
        self.assertFalse(Path(self.db_path).exists())

    def test_manifest_requires_unambiguous_checked_files(self):
        data = _valid_gguf()
        digest = hashlib.sha256(data).hexdigest()
        for name in ("a", "b"):
            (self.drive / name).mkdir()
            (self.drive / name / "w.gguf").write_bytes(data)
        sums = self.drive / "SHA256SUMS"
        args = {"path": str(self.drive), "verify_sha256": True, "min_free_gb": 0}
        sums.write_text(f"{digest}  w.gguf")
        res = self.call("bundle_verify", args)
        self.assertEqual(res["sha256_status"], "failed")
        sums.write_text(f"{digest}  a/w.gguf")
        res = self.call("bundle_verify", args)
        self.assertEqual(res["sha256_status"], "partial")
        self.assertFalse(res["ready"])
        for bad in ("", '{"files":[{}]}', json.dumps({"a/../w.gguf": digest}),
                    json.dumps({"a/\x00": digest}), f"{digest}  a/w.gguf\n{'0'*64}  ./a/w.gguf",
                    "\n".join(f"{digest}  {i}.bin" for i in range(501))):
            sums.write_text(bad)
            result = self.call("bundle_verify", args)
            self.assertEqual(result["error"]["code"], "torrent.bad_field")

    def test_linked_root_and_unreadable_subtree_block_readiness(self):
        folder = self.drive / "models"
        folder.mkdir()
        (self.drive / "good.gguf").write_bytes(_valid_gguf())
        real_lstat = os.lstat

        def linked(path, *args, **kwargs):
            if Path(path) == folder:
                return SimpleNamespace(st_mode=stat.S_IFLNK)
            return real_lstat(path, *args, **kwargs)

        with mock.patch.object(os, "lstat", linked):
            self.assertFalse(self.call("bundle_verify", {"path": str(folder)})["ok"])
            self.assertEqual(self.call("bundle_verify", {"path": str(self.drive)})["status"], "corrupt")
        scan = os.scandir

        def denied(path):
            if Path(path) == folder:
                raise PermissionError()
            return scan(path)

        with mock.patch.object(os, "scandir", denied):
            self.assertEqual(self.call("bundle_verify", {"path": str(self.drive)})["status"], "corrupt")

    def test_ui_strict_csp_and_bundle_verifier_wired(self):
        html = (APP / "ui" / "index.html").read_text("utf-8")
        js = (APP / "ui" / "app.js").read_text("utf-8")
        css = (APP / "ui" / "styles.css").read_text("utf-8")
        self.assertIn("Content-Security-Policy", html)
        self.assertNotRegex(html, r"\bstyle\s*=")
        self.assertNotRegex(html, r"\bon[a-z]+\s*=")
        self.assertNotIn("innerHTML", js)
        self.assertNotRegex(js, r"\bstyle\s*:\s*\{")
        self.assertIn("Bundle &amp; Shard Verifier", html)
        self.assertIn("bundle_verify", js)
        self.assertIn("value.trim() || '2'", js)
        self.assertIn("script-src 'self'; style-src 'self'", html)
        self.assertNotIn("unsafe-inline", html)
        self.assertIn("tabular-nums", css)


if __name__ == "__main__":
    unittest.main()
