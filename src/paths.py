"""Destination guards: writes stay on portable storage or inside Rocko's model/download folders."""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat

STATE_ROOT = Path(os.environ.get("AR_STATE_ROOT") or "/var/lib/agent-rocko")
E_ROOT = Path("E:/") if os.name == "nt" else Path("/mnt/e")
MODEL_PRESETS = ("torrents", "hub", "lora", "omni", "tts")
_C_DRIVE_RE = re.compile(r"^(?:[Cc]:(?:/|\\|$)|/mnt/c(?:/|$)|/cygdrive/c(?:/|$))", re.IGNORECASE)


class PathError(ValueError):
    pass


def _effective_state_root() -> Path:
    env_state = (os.environ.get("AR_STATE_ROOT") or "").strip()
    if env_state:
        return Path(env_state)
    return STATE_ROOT


def models_dir() -> Path:
    return _effective_state_root() / "models"


def datasets_dir() -> Path:
    return models_dir() / "hf_datasets"


def downloads_dir() -> Path:
    app_dir = (os.environ.get("ROCKO_APP_DIR") or "").strip()
    if app_dir:
        return Path(app_dir) / "data" / "downloads"
    return _effective_state_root() / "apps" / "rocko-torrent" / "data" / "downloads"


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


_FORBIDDEN_STATE_SUBDIRS = ("components", "secrets", "auth", "guardian-state", "apps", "config")


def _is_forbidden_code_or_state(path: Path) -> bool:
    norm = str(path).replace("\\", "/").rstrip("/").lower()
    if _C_DRIVE_RE.match(norm):
        return True
    for forbidden_root in (
        E_ROOT / "AgentRocko",
        E_ROOT / "AgentRocko_apps",
    ):
        real_f = Path(os.path.realpath(forbidden_root))
        if _inside(path, real_f):
            return True
    state_root = _effective_state_root()
    real_state = Path(os.path.realpath(state_root))
    if path == real_state:
        return True
    real_downloads = Path(os.path.realpath(downloads_dir()))
    for subdir in _FORBIDDEN_STATE_SUBDIRS:
        real_f = Path(os.path.realpath(state_root / subdir))
        if _inside(path, real_f):
            if subdir == "apps" and _inside(path, real_downloads):
                continue
            return True
    return False


def is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def refuse_links(path: Path) -> None:
    for component in (*reversed(path.parents), path):
        if is_link(os.lstat(component)):
            raise PathError("symlink or reparse point refused")


def resolve_destination(raw: str, *, refuse_symlinks: bool = False) -> Path:
    """Return the real path for a user-supplied folder, or raise PathError."""
    raw = str(raw or "")
    text = raw.strip()
    # Checked before stripping, which would silently drop leading or trailing ones.
    if not text or len(text) > 500 or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise PathError("destination is empty or invalid")
    if _C_DRIVE_RE.match(text):
        raise PathError("C: drive destinations are prohibited")
    if ".." in text.replace("\\", "/").split("/"):
        raise PathError("'..' is not allowed in a destination")
    drive = re.match(r"^([A-Za-z]):(.*)$", text)
    if drive:
        drv = drive.group(1).lower()
        rest = drive.group(2)
        if drv == "c" or rest[:1] not in ("", "/", "\\"):
            raise PathError("C: drive and relative drive paths are prohibited")
        e_root_str = str(E_ROOT).replace("\\", "/").rstrip("/")
        if drv != "e":
            raise PathError("only the E: drive is allowed")
        rest_clean = rest.replace("\\", "/").lstrip("/")
        if os.name == "nt":
            if e_root_str.lower() == "e:":
                text = "E:/" + rest_clean
            else:
                raw_win = Path(os.path.normpath("E:/" + rest_clean))
                state_root = _effective_state_root()
                real_roots = [E_ROOT, state_root, downloads_dir()]
                if E_ROOT.parent != Path(E_ROOT.anchor):
                    real_roots.append(E_ROOT.parent)
                if any(_inside(raw_win, r) for r in real_roots):
                    text = "E:/" + rest_clean
                else:
                    text = e_root_str + "/" + rest_clean
        else:
            text = e_root_str + "/" + rest_clean
    elif "\\" in text:
        raise PathError("backslashes are only allowed in drive paths")
    if not os.path.isabs(text):
        raise PathError("destination must be an absolute path")
    path = Path(os.path.normpath(text))
    if refuse_symlinks:
        if not any(_inside(path, root) for root in (E_ROOT, models_dir(), downloads_dir())):
            raise PathError("outside allowed storage")
        try:
            refuse_links(path)
        except OSError as exc:
            raise PathError("inaccessible destination") from exc
    real = Path(os.path.realpath(path))
    if _is_forbidden_code_or_state(real):
        raise PathError("destination targets a protected Agent Rocko core, app, or component folder")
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
