"""Rocko Torrent backend entrypoint. Exposes invoke(tool, arguments, context)."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import connectors  # noqa: E402
import db  # noqa: E402
import magnet as mg  # noqa: E402
import paths  # noqa: E402
import service  # noqa: E402

MANIFEST = json.loads((Path(__file__).resolve().parent.parent / "rocko-app.json").read_text("utf-8"))
SCHEMAS = {t["name"]: t["input_schema"] for t in MANIFEST["tools"]}
WRITES = frozenset({"torrent_add", "torrent_control", "settings_save", "feed_save", "feed_delete"})
MAX_OUTPUT = 34_000
TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int,
         "number": (int, float)}


def _validate(value, schema: dict, where: str) -> None:
    kind = schema["type"]
    ok = isinstance(value, TYPES[kind]) and (kind == "boolean" or not isinstance(value, bool))
    if ok and "enum" in schema:
        ok = value in schema["enum"]
    if ok and kind == "string":
        ok = len(value) <= schema.get("maxLength", 4096)
    if ok and kind in ("integer", "number"):
        ok = schema.get("minimum", value) <= value <= schema.get("maximum", value)
    if ok and kind == "array":
        ok = len(value) <= schema.get("maxItems", 1000)
        for item in value if ok else []:
            _validate(item, schema["items"], where)
    if ok and kind == "object":
        unknown = set(value) - set(schema["properties"])
        missing = set(schema.get("required", [])) - set(value)
        if unknown or missing:
            raise service.ToolError(
                "torrent.bad_field", f"unknown: {sorted(unknown)[:5]}; missing: {sorted(missing)}")
        for key, item in value.items():
            _validate(item, schema["properties"][key], key)
    if not ok:
        raise service.ToolError("torrent.bad_field", f"invalid value for {where}")


def _sanitize_output(value):
    """Strip ANSI escape sequences and C0/C1 control chars from tool output strings."""
    if isinstance(value, str):
        return mg.sanitize_text(value, single_line=False)
    if isinstance(value, list):
        return [_sanitize_output(item) for item in value]
    if isinstance(value, dict):
        return {k: _sanitize_output(v) for k, v in value.items()}
    return value


def _json_byte_len(obj) -> int:
    ascii_len = len(json.dumps(obj, ensure_ascii=True).encode("utf-8"))
    utf8_len = len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))
    return max(ascii_len, utf8_len)


def _fit(result: dict) -> dict:
    """Keep replies strictly under Agent Rocko's 40 KiB stdout budget (both ASCII and UTF-8)."""
    result = _sanitize_output(result)
    while _json_byte_len(result) > MAX_OUTPUT:
        lists = [k for k, v in result.items() if isinstance(v, list) and v]
        if lists:
            key = max(lists, key=lambda k: _json_byte_len(result[k]))
            cur = result[key]
            new_len = (len(cur) * 9 // 10) if len(cur) > 1 else 0
            result[key] = cur[:new_len]
            continue
        str_keys = [
            k for k, v in result.items()
            if isinstance(v, str) and len(v) > 256 and k not in ("infohash", "torrent_id")
        ]
        if str_keys:
            key = max(str_keys, key=lambda k: len(result[k]))
            result[key] = result[key][: len(result[key]) // 2]
            continue
        return {"ok": False, "error": {"code": "torrent.too_large", "message": "reply too large"}}
    return result


def _error(code: str, message: str, **extra) -> dict:
    clean_msg = mg.sanitize_text(message, max_len=300)
    return {"ok": False, "error": {"code": code, "message": clean_msg, **extra}}


def _resolve_raw_db_path(context: dict) -> str:
    raw = context.get("db_path")
    if raw:
        return str(raw)
    data_dir = context.get("data_dir")
    if data_dir:
        return str(Path(str(data_dir)) / "app.sqlite3")
    raise service.ToolError("torrent.not_ready", "db_path or data_dir is required in context")


def invoke(tool: str, arguments: dict, context: dict) -> dict:
    try:
        if tool not in SCHEMAS:
            return _error("torrent.unknown_tool", "unknown tool")
        args = arguments if arguments is not None else {}
        _validate(args, SCHEMAS[tool], "arguments")
        read_only = bool(context.get("read_only"))
        if read_only and tool in WRITES:
            return _error("torrent.read_only", "this call is read-only")
        raw_db_path = _resolve_raw_db_path(context)
        db_path = db.resolve_db_path(raw_db_path)
        con = db.connect(raw_db_path, read_only)
        try:
            env = service.Env(con, Path(db_path).parent, db_path, read_only)
            result = getattr(service, tool)(env, args)
        finally:
            con.close()
        return _fit({"ok": True, **result})
    except service.ToolError as exc:
        return _error(exc.code, str(exc), **exc.extra)
    except paths.PathError as exc:
        return _error("torrent.bad_destination", str(exc))
    except mg.SourceError as exc:
        return _error("torrent.bad_source", str(exc))
    except connectors.FetchError as exc:
        return _error("torrent.network", str(exc))
    except sqlite3.OperationalError as exc:
        return _error("torrent.not_ready", str(exc))
    except Exception as exc:  # no tracebacks or URLs in replies
        return _error("torrent.internal", f"internal error ({type(exc).__name__})")
