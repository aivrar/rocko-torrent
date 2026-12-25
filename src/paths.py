"""Destination guards: writes stay on E: or inside Rocko's model/download folders."""
from __future__ import annotations

import os
from pathlib import Path
import re

STATE_ROOT = Path("/var/lib/agent-rocko")
E_ROOT = Path("/mnt/e")
MODEL_PRESETS = ("torrents", "hub", "lora", "omni", "tts")


class PathError(ValueError):
    pass


def models_dir() -> Path:
    return STATE_ROOT / "models"


def datasets_dir() -> Path:
    return models_dir() / "hf_datasets"


def downloads_dir() -> Path:
    return STATE_ROOT / "apps" / "rocko-torrent" / "data" / "downloads"


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def resolve_destination(raw: str) -> Path:
    """Return the real path for a user-supplied folder, or raise PathError."""
    raw = str(raw or "")
    text = raw.strip()
    # Checked before stripping, which would silently drop leading or trailing ones.
    if not text or len(text) > 500 or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise PathError("destination is empty or invalid")
    drive = re.match(r"^([A-Za-z]):(.*)$", text)
    if drive:
        if drive.group(1).lower() != "e" or drive.group(2)[:1] not in ("", "/", "\\"):
            raise PathError("only the E: drive is allowed")
        text = str(E_ROOT) + "/" + drive.group(2).replace("\\", "/").lstrip("/")
    elif "\\" in text:
        raise PathError("backslashes are only allowed in E:\\ paths")
    if ".." in text.split("/"):
        raise PathError("'..' is not allowed in a destination")
    if not os.path.isabs(text):
        raise PathError("destination must be an absolute path")
    path = Path(os.path.normpath(text))
    # realpath follows symlinks, so a link pointing elsewhere is refused.
    real = Path(os.path.realpath(path))
    roots = [E_ROOT, models_dir(), downloads_dir()]
    if not any(_inside(path, r) for r in roots) or not any(
        _inside(real, Path(os.path.realpath(r))) for r in roots
    ):
        raise PathError(f"destination must be on E: ({E_ROOT}), in {models_dir()} or in {downloads_dir()}")
    return real


def child(base: Path, relpath: str) -> Path:
    """A file inside a torrent folder; refuses traversal and symlink escapes."""
    real_base = Path(os.path.realpath(base))
    target = Path(os.path.realpath(real_base / relpath))
    if target == real_base or real_base not in target.parents:
        raise PathError(f"file path escapes the destination: {relpath}")
    return target


def base_for(category: str, preset: str, settings: dict) -> Path:
    own = {"dataset": "hf_datasets", "media": "media", "files": "downloads"}.get(category)
    if own and preset not in ("", own):
        raise PathError(f"preset does not belong to category {category}")
    if category == "model":
        preset = preset or settings.get("default_model_preset") or "torrents"
        if preset not in MODEL_PRESETS:
            raise PathError("unknown model preset")
        return resolve_destination(str(models_dir() / preset))
    if category == "dataset":
        return resolve_destination(str(datasets_dir()))
    if category in ("media", "files"):
        custom = settings.get(f"custom_{category}_dir")
        return resolve_destination(custom or str(downloads_dir() / category))
    raise PathError("category must be model, dataset, media or files")
