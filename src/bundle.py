"""Multi-shard AI model bundle verification: shard completeness, header sanity, SHA-256 & storage guards."""
from __future__ import annotations

import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import zipfile

import paths

MODEL_EXTENSIONS = (".gguf", ".safetensors", ".bin")
MAX_WALK_ENTRIES = 5_000
MAX_WALK_DEPTH = 16
MAX_MODEL_FILES = 500
MAX_MANIFEST_BYTES = 4 << 20
MAX_SAFETENSORS_HEADER_BYTES = 100 << 20
MAX_SAFETENSORS_JSON_PARSE = 16 << 20
AUTO_MANIFEST_NAMES = ("SHA256SUMS", "sha256sums.txt", "checksums.sha256", "manifest.sha256.json")

_SHARD_RE = re.compile(
    r"^(?P<prefix>.+?)-(?P<index>\d{1,6})-of-(?P<total>\d{1,6})(?P<ext>\.(?:gguf|safetensors|bin))$",
    re.IGNORECASE,
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SHA256_LINE_RE = re.compile(r"^(?P<hash>[0-9a-fA-F]{64})\s+\*?(?P<path>.+?)\s*$")


class BundleError(ValueError):
    pass


def _is_portable_storage(raw_path: str, resolved: Path) -> bool:
    for candidate in (raw_path, str(resolved)):
        norm = str(candidate or "").strip().replace("\\", "/")
        if not norm:
            continue
        if paths._C_DRIVE_RE.match(norm):
            return False
    return True


def _check_model_file(path: Path, ext: str, size: int) -> list[str]:
    if size <= 0:
        return ["zero_byte"]
    try:
        if ext == ".gguf":
            with open(path, "rb") as f:
                hdr = f.read(24)
            if len(hdr) < 24:
                return ["truncated_gguf_header"]
            if hdr[:4] != b"GGUF":
                return ["invalid_gguf_magic"]
            ver = struct.unpack("<I", hdr[4:8])[0]
            if ver not in (2, 3):
                return [f"unsupported_gguf_version:{ver}"]
            tensor_count, meta_count = struct.unpack("<QQ", hdr[8:24])
            if tensor_count > 10_000_000 or meta_count > 100_000:
                return ["invalid_gguf_counts"]
            if size < 24 + 24 * tensor_count + 13 * meta_count:
                return ["truncated_gguf_header"]
            return []

        if ext == ".safetensors":
            if size < 10:
                return ["truncated_safetensors_header"]
            with open(path, "rb") as f:
                hdr_len = struct.unpack("<Q", f.read(8))[0]
                if hdr_len == 0 or hdr_len > MAX_SAFETENSORS_HEADER_BYTES or 8 + hdr_len > size:
                    return ["invalid_safetensors_header_length"]
                if hdr_len <= MAX_SAFETENSORS_JSON_PARSE:
                    raw_hdr = f.read(hdr_len)
                    if len(raw_hdr) != hdr_len:
                        return ["truncated_safetensors_header"]
                    try:
                        parsed = json.loads(raw_hdr.decode("utf-8"), object_pairs_hook=_unique_keys)
                    except (ValueError, RecursionError):
                        return ["invalid_safetensors_json"]
                    if not isinstance(parsed, dict):
                        return ["invalid_safetensors_json"]
                    payload_bytes = size - 8 - hdr_len
                    spans = []
                    for key, meta in parsed.items():
                        if key == "__metadata__":
                            continue
                        if not isinstance(meta, dict):
                            return ["invalid_safetensors_tensor_meta"]
                        offsets = meta.get("data_offsets")
                        if (
                            not isinstance(offsets, list)
                            or len(offsets) != 2
                            or any(isinstance(x, bool) or not isinstance(x, int) for x in offsets)
                        ):
                            return ["invalid_safetensors_offsets"]
                        start, end = offsets
                        if start < 0 or end < start or end > payload_bytes:
                            return ["truncated_safetensors_data"]
                        shape = meta.get("shape")
                        dtype = meta.get("dtype")
                        if (not isinstance(dtype, str) or not dtype or not isinstance(shape, list)
                                or any(type(d) is not int or d < 0 for d in shape)):
                            return ["invalid_safetensors_tensor_meta"]
                        spans.append((start, end))
                    cursor = 0
                    for start, end in sorted(spans):
                        if start != cursor:
                            return ["invalid_safetensors_offsets"]
                        cursor = end
                    if cursor != payload_bytes:
                        return ["invalid_safetensors_offsets"]
                else:
                    return ["safetensors_header_exceeds_parse_limit"]
            return []

        if ext == ".bin":
            with open(path, "rb") as f:
                magic = f.read(4)
                if magic in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
                    f.seek(0)
                    try:
                        with zipfile.ZipFile(f, "r") as zf:
                            if not zf.infolist():
                                return ["empty_zip_bin"]
                    except (zipfile.BadZipFile, NotImplementedError, ValueError, struct.error):
                        return ["corrupt_zip_bin"]
            return []
    except (OSError, struct.error) as exc:
        return [f"unreadable:{type(exc).__name__}"]
    return []


def _clean_manifest_relpath(raw: str) -> str:
    cleaned = str(raw or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/") or re.match(r"^[A-Za-z]:", cleaned):
        raise BundleError("manifest contains absolute path")
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(p.rstrip(" .") == "" or ":" in p or any(ord(c) < 32 for c in p) for p in parts):
        raise BundleError("manifest contains unsafe relative path")
    return "/".join(parts)


def parse_sha256_manifest(manifest_path: Path) -> dict[str, str]:
    try:
        st = os.lstat(manifest_path)
    except OSError as exc:
        raise BundleError(f"cannot stat manifest: {type(exc).__name__}") from exc
    if paths.is_link(st) or not stat.S_ISREG(st.st_mode):
        raise BundleError("SHA-256 manifest must be a regular non-symlink file")
    if st.st_size > MAX_MANIFEST_BYTES:
        raise BundleError("SHA-256 manifest exceeds 4 MiB limit")
    try:
        text = manifest_path.read_text("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BundleError(f"manifest is not readable UTF-8: {type(exc).__name__}") from exc

    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        try:
            data = json.loads(stripped, object_pairs_hook=_unique_keys)
        except (ValueError, RecursionError) as exc:
            raise BundleError("invalid JSON SHA-256 manifest") from exc
        if not isinstance(data, dict):
            raise BundleError("unsupported JSON manifest structure")
        if isinstance(data.get("files"), list):
            return _validated_hashes((entry.get("path"), entry.get("sha256"))
                                     if isinstance(entry, dict) else (None, None)
                                     for entry in data["files"])
        return _validated_hashes(data.items())

    def lines():
        for line in text.splitlines():
            item = line.strip()
            if not item or item.startswith("#"):
                continue
            match = _SHA256_LINE_RE.match(item)
            if not match:
                raise BundleError("invalid SHA-256 manifest line")
            yield match.group("path"), match.group("hash")

    return _validated_hashes(lines())


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _validated_hashes(entries) -> dict[str, str]:
    hashes = {}
    for name, digest in entries:
        if len(hashes) >= MAX_MODEL_FILES:
            raise BundleError("too many SHA-256 manifest entries")
        if not isinstance(name, str) or not isinstance(digest, str) or not _SHA256_HEX_RE.fullmatch(digest.strip()):
            raise BundleError("invalid SHA-256 manifest entry")
        rel = _clean_manifest_relpath(name)
        if rel in hashes:
            raise BundleError("duplicate SHA-256 manifest path")
        hashes[rel] = digest.strip().lower()
    if not hashes:
        raise BundleError("empty SHA-256 manifest")
    return hashes


def _discover_manifest(dest_root: Path) -> Path | None:
    for name in AUTO_MANIFEST_NAMES:
        cand = dest_root / name
        try:
            os.lstat(cand)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise BundleError("cannot inspect SHA-256 manifest") from exc
        return cand
    return None


_CACHE_RELEASE_MIN_BYTES = 4 << 20


def _release_file_cache(handle) -> None:
    fadvise = getattr(os, "posix_fadvise", None)
    dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
    if fadvise is None or dontneed is None:
        return
    try:
        fd = handle.fileno()
        if os.fstat(fd).st_size >= _CACHE_RELEASE_MIN_BYTES:
            fadvise(fd, 0, 0, dontneed)
    except (OSError, ValueError):
        pass


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
        _release_file_cache(handle)
    return digest.hexdigest()


def verify_bundle(
    dest_root: Path,
    *,
    raw_path: str = "",
    verify_sha256: bool = False,
    manifest_path: Path | None = None,
    preset_hashes: dict[str, str] | None = None,
    min_free_gb: float = 2.0,
) -> dict:
    issues: list[dict[str, str]] = []

    def add_issue(level: str, message: str) -> None:
        if len(issues) < 100:
            issues.append({"level": level, "message": message[:300]})

    portable_ok = _is_portable_storage(raw_path or str(dest_root), dest_root)
    if not portable_ok:
        raise BundleError("Bundle path targets prohibited C: drive storage.")

    try:
        free_bytes = int(shutil.disk_usage(dest_root).free)
    except OSError:
        free_bytes = 0
    min_free_bytes = int(round(max(0.0, float(min_free_gb)) * (1 << 30)))
    disk_space_ok = free_bytes >= min_free_bytes
    if not disk_space_ok:
        free_gib = free_bytes / (1 << 30)
        add_issue("warning", f"Low free disk space: {free_gib:.2f} GiB free (threshold {min_free_gb:.2f} GiB).")

    model_files: list[dict] = []
    corrupt_files: list[dict] = []
    ext_counts = {"gguf": 0, "safetensors": 0, "bin": 0}
    total_size_bytes = 0
    shard_groups: dict[tuple[str, str, str], dict] = {}
    walked_entries = 0
    walk_overflow = False
    walk_failed = False

    stack: list[tuple[Path, int]] = [(dest_root, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > MAX_WALK_DEPTH:
            walk_overflow = True
            break
        try:
            with os.scandir(current) as it:
                entries = sorted(islice(it, MAX_WALK_ENTRIES - walked_entries + 1), key=lambda e: e.name)
        except OSError as exc:
            walk_failed = True
            add_issue("error", f"Unreadable directory {current.name}: {type(exc).__name__}")
            continue
        for entry in entries:
            walked_entries += 1
            if walked_entries > MAX_WALK_ENTRIES:
                walk_overflow = True
                break
            entry_path = Path(entry.path)
            name_low = entry.name.lower()
            ext = next((e for e in MODEL_EXTENSIONS if name_low.endswith(e)), "")
            try:
                st = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode):
                    st = os.lstat(entry_path)  # DirEntry may hide junction attributes on Windows.
            except OSError as exc:
                walk_failed = True
                add_issue("error", f"Cannot inspect {entry.name}: {type(exc).__name__}")
                if ext:
                    rel = entry_path.relative_to(dest_root).as_posix()
                    corrupt_files.append({"path": rel, "size_bytes": 0, "reasons": [f"unreadable:{type(exc).__name__}"]})
                continue
            if paths.is_link(st):
                walk_failed = True
                if not ext:
                    add_issue("error", f"Linked entry refused: {entry.name}")
                if ext:
                    rel = entry_path.relative_to(dest_root).as_posix()
                    corrupt_files.append({"path": rel, "size_bytes": 0, "reasons": ["symlink_refused"]})
                    add_issue("error", f"Symlinked model file refused: {rel}")
                continue
            if stat.S_ISDIR(st.st_mode):
                if paths._is_forbidden_code_or_state(entry_path):
                    walk_failed = True
                    add_issue("error", f"Protected directory refused: {entry.name}")
                    continue
                stack.append((entry_path, depth + 1))
                continue
            if not ext:
                continue
            if len(model_files) >= MAX_MODEL_FILES:
                walk_overflow = True
                break
            rel = entry_path.relative_to(dest_root).as_posix()
            if not stat.S_ISREG(st.st_mode):
                corrupt_files.append({"path": rel, "size_bytes": 0, "reasons": ["non_regular_file"]})
                continue
            try:
                checked = paths.child(dest_root, rel)
            except (paths.PathError, OSError) as exc:
                corrupt_files.append({"path": rel, "size_bytes": 0, "reasons": [f"escaping_path:{type(exc).__name__}"]})
                continue
            size = int(st.st_size)
            total_size_bytes += size
            ext_counts[ext.lstrip(".")] += 1
            reasons = _check_model_file(checked, ext, size)
            model_files.append({"path": rel, "size_bytes": size, "extension": ext, "ok": not reasons})
            if reasons:
                corrupt_files.append({"path": rel, "size_bytes": size, "reasons": reasons})
                add_issue("error", f"Corrupt or invalid model file '{rel}': {', '.join(reasons)}")

            m = _SHARD_RE.match(entry.name)
            if m:
                rel_parent = entry_path.parent.relative_to(dest_root).as_posix()
                parent_key = "" if rel_parent == "." else rel_parent
                prefix = m.group("prefix")
                idx_str, tot_str = m.group("index"), m.group("total")
                idx_num, tot_num = int(idx_str), int(tot_str)
                ext_canon = m.group("ext").lower()
                gkey = (os.path.normcase(parent_key), os.path.normcase(prefix), ext_canon)
                grp = shard_groups.setdefault(
                    gkey,
                    {
                        "parent": parent_key,
                        "prefix": prefix,
                        "ext": ext_canon,
                        "pad_width": max(len(idx_str), len(tot_str)),
                        "totals": set(),
                        "indices": {},
                        "duplicates": [],
                    },
                )
                grp["pad_width"] = max(grp["pad_width"], len(idx_str), len(tot_str))
                grp["totals"].add(tot_num)
                if idx_num in grp["indices"]:
                    grp["duplicates"].append(idx_num)
                else:
                    grp["indices"][idx_num] = rel
        if walk_overflow:
            break

    if walk_overflow:
        add_issue("error", "Directory walk safety limit exceeded.")

    shard_sets: list[dict] = []
    any_incomplete_shards = False
    for gkey in sorted(shard_groups):
        grp = shard_groups[gkey]
        parent_prefix = f"{grp['parent']}/" if grp["parent"] else ""
        group_name = f"{parent_prefix}{grp['prefix']}{grp['ext']}"
        totals = grp["totals"]
        expected = max(totals) if totals else 0
        present_set = set(grp["indices"])
        valid_total = len(totals) == 1 and 1 <= expected <= 10_000
        out_of_range = sorted(i for i in present_set if i < 1 or i > expected)
        missing_indices: list[int] = []
        missing_files: list[str] = []
        if expected > 0 and expected <= 10_000:
            missing_indices = [i for i in range(1, expected + 1) if i not in present_set]
            pad = grp["pad_width"]
            missing_files = [
                f"{parent_prefix}{grp['prefix']}-{i:0{pad}d}-of-{expected:0{pad}d}{grp['ext']}"
                for i in missing_indices[:50]
            ]
        complete = valid_total and not missing_indices and not out_of_range and not grp["duplicates"]
        if not complete:
            any_incomplete_shards = True
            if len(totals) > 1:
                add_issue("error", f"Shard group '{group_name}' has conflicting shard totals: {sorted(totals)}")
            if missing_indices:
                shown = ", ".join(str(i) for i in missing_indices[:10])
                more = f" (+{len(missing_indices) - 10} more)" if len(missing_indices) > 10 else ""
                add_issue("error", f"Shard group '{group_name}' is missing {len(missing_indices)} of {expected} shards: [{shown}{more}]")
            if out_of_range:
                add_issue("error", f"Shard group '{group_name}' has out-of-range shard indices: {out_of_range[:10]}")
            if grp["duplicates"]:
                add_issue("warning", f"Shard group '{group_name}' has duplicate shard indices: {sorted(set(grp['duplicates']))[:10]}")
        shard_sets.append({
            "group": group_name,
            "extension": grp["ext"],
            "expected_shards": expected,
            "present_shards": len(present_set),
            "complete": complete,
            "missing_indices": missing_indices[:50],
            "missing_files": missing_files,
        })

    # Optional SHA-256 verification
    sha256_status = "not_available"
    sha256_source = ""
    sha256_checked = 0
    sha256_matched = 0
    sha256_mismatched: list[str] = []
    sha256_missing: list[str] = []

    if manifest_path is not None or verify_sha256:
        expected_hashes: dict[str, str] = {}
        if manifest_path is not None:
            expected_hashes = parse_sha256_manifest(manifest_path)
            sha256_source = str(manifest_path)
        elif preset_hashes:
            expected_hashes = _validated_hashes(preset_hashes.items())
            sha256_source = "torrent_manifest"
        else:
            auto = _discover_manifest(dest_root)
            if auto is not None:
                expected_hashes = parse_sha256_manifest(auto)
                sha256_source = auto.name

        if expected_hashes:
            models = {item["path"] for item in model_files}
            matched_paths = set()
            for rel, expected_digest in expected_hashes.items():
                candidate_rel = rel
                # A torrent can add one enclosing folder. Never substitute an
                # unrelated basename or choose between ambiguous matches.
                try:
                    literal = dest_root / rel
                    try:
                        paths.refuse_links(literal)
                    except FileNotFoundError:
                        matches = [p for p in models if p.partition("/")[2] == rel
                                   or rel == f"{dest_root.name}/{p}"]
                        if len(matches) != 1:
                            raise
                        candidate_rel = matches[0]
                        literal = dest_root / candidate_rel
                        paths.refuse_links(literal)
                    target = paths.child(dest_root, candidate_rel)
                    if any(paths._is_forbidden_code_or_state(parent)
                           for parent in target.parents if dest_root in parent.parents):
                        raise paths.PathError("protected directory")
                    st = os.lstat(literal)
                    if paths.is_link(st) or not stat.S_ISREG(st.st_mode):
                        sha256_mismatched.append(candidate_rel)
                        add_issue("error", f"SHA-256 target is symlink or non-regular file: {candidate_rel}")
                        continue
                except FileNotFoundError:
                    sha256_missing.append(rel)
                    add_issue("error", f"Manifest file missing from disk: {rel}")
                    continue
                except (paths.PathError, OSError):
                    sha256_missing.append(rel)
                    add_issue("error", f"Manifest file unreadable or outside bundle: {rel}")
                    continue
                sha256_checked += 1
                try:
                    actual = _hash_file(target)
                except OSError:
                    sha256_mismatched.append(candidate_rel)
                    add_issue("error", f"Failed reading file for SHA-256: {candidate_rel}")
                    continue
                if actual == expected_digest.lower():
                    matched_paths.add(candidate_rel)
                    sha256_matched += 1
                else:
                    sha256_mismatched.append(candidate_rel)
                    add_issue("error", f"SHA-256 mismatch for '{candidate_rel}'")

            if sha256_mismatched or sha256_missing:
                sha256_status = "failed"
            elif sha256_checked > 0:
                sha256_status = "verified" if models <= matched_paths else "partial"
                if sha256_status == "partial":
                    add_issue("warning", "Some model files lack SHA-256 coverage.")
        elif verify_sha256:
            add_issue("info", "No SHA-256 manifest found in bundle directory or torrent metadata.")

    if not model_files and not corrupt_files:
        add_issue("warning", "No .gguf, .safetensors, or .bin model files found in directory.")

    if corrupt_files or sha256_mismatched or walk_overflow or walk_failed:
        status = "corrupt"
    elif any_incomplete_shards or sha256_missing:
        status = "incomplete"
    elif not model_files:
        status = "empty"
    elif not disk_space_ok or sha256_status == "partial":
        status = "warning"
    else:
        status = "valid"

    return {
        "path": str(dest_root),
        "status": status,
        "ready": status == "valid",
        "portable_storage_ok": portable_ok,
        "disk_space_ok": disk_space_ok,
        "free_bytes": free_bytes,
        "min_free_bytes": min_free_bytes,
        "model_file_count": len(model_files),
        "total_size_bytes": total_size_bytes,
        "extension_counts": ext_counts,
        "shard_sets": shard_sets[:100],
        "corrupt_files": corrupt_files[:100],
        "sha256_status": sha256_status,
        "sha256_source": sha256_source,
        "sha256_checked": sha256_checked,
        "sha256_matched": sha256_matched,
        "sha256_mismatched": sha256_mismatched[:100],
        "sha256_missing": sha256_missing[:100],
        "issues": issues,
    }
