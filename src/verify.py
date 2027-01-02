"""SHA-256 verification and careful file removal."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

import paths


def expected_hash(path: str, hashes: dict) -> str:
    """Match a torrent path (which may carry a root folder) against a repo manifest."""
    if path in hashes:
        return hashes[path]
    tail = path.split("/", 1)[-1]
    return hashes.get(tail, "")


_CACHE_RELEASE_MIN_BYTES = 4 << 20


def release_file_cache(handle) -> None:
    """Advise Linux/WSL2 to evict large model/archive pages from RAM after hashing or download."""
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


def evict_path_cache(path: Path) -> None:
    """Best-effort page-cache eviction for a single regular non-symlink file >= 4 MiB."""
    fadvise = getattr(os, "posix_fadvise", None)
    dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
    if fadvise is None or dontneed is None:
        return
    try:
        st = os.lstat(path)
        if paths.is_link(st) or st.st_size < _CACHE_RELEASE_MIN_BYTES:
            return
        with open(path, "rb") as handle:
            release_file_cache(handle)
    except OSError:
        pass


def evict_downloaded_files(base: str, files: list, selected: list) -> None:
    """Best-effort page-cache eviction for finished torrent files >= 4 MiB."""
    if getattr(os, "posix_fadvise", None) is None or getattr(os, "POSIX_FADV_DONTNEED", None) is None:
        return
    wanted = [f for f in files if not selected or f.get("index") in selected]
    for item in wanted:
        rel = item.get("path")
        if not rel:
            continue
        try:
            target = paths.child(Path(base), rel)
            evict_path_cache(target)
        except (OSError, paths.PathError):
            continue


def verify_files(base: str, files: list, selected: list) -> str:
    wanted = [f for f in files if not selected or f["index"] in selected]
    checked = [f for f in wanted if f.get("sha256")]
    if not checked:
        return "not_available"
    for item in checked:
        digest = hashlib.sha256()
        try:
            with open(paths.child(Path(base), item["path"]), "rb") as handle:
                while chunk := handle.read(1 << 20):
                    digest.update(chunk)
                release_file_cache(handle)
        except (OSError, paths.PathError):
            return "failed"
        if digest.hexdigest() != item["sha256"].lower():
            return "failed"
    return "verified" if len(checked) == len(wanted) else "partial"


def delete_files(base: str, files: list) -> int:
    """Delete only the torrent's own files, then any folders left empty. Never rmtree."""
    root = paths.resolve_destination(base)
    removed, parents = 0, {root}
    for item in files:
        target = root / item["path"]
        try:
            paths.child(root, item["path"])
            if target.is_file() and not target.is_symlink():
                target.unlink()
                removed += 1
                parents.update(p for p in target.parents if root in p.parents)
        except (OSError, paths.PathError):
            continue
    for folder in sorted(parents, key=lambda p: len(p.parts), reverse=True):
        try:
            os.rmdir(folder)
        except OSError:
            pass
    return removed
