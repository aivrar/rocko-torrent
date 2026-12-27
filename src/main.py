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


def _fit(result: dict) -> dict:
    """Keep replies under 40 KiB by shortening the largest list."""
    while len(json.dumps(result)) > MAX_OUTPUT:
        lists = [k for k, v in result.items() if isinstance(v, list) and v]
        if not lists:
            return {"ok": False, "error": {"code": "torrent.too_large", "message": "reply too large"}}
        key = max(lists, key=lambda k: len(json.dumps(result[k])))
        result[key] = result[key][: len(result[key]) * 9 // 10]
    return result


def _error(code: str, message: str, **extra) -> dict:
    return {"ok": False, "error": {"code": code, "message": message[:300], **extra}}


def invoke(tool: str, arguments: dict, context: dict) -> dict:
    try:
        if tool not in SCHEMAS:
            return _error("torrent.unknown_tool", "unknown tool")
        args = arguments if arguments is not None else {}
        _validate(args, SCHEMAS[tool], "arguments")
        read_only = bool(context.get("read_only"))
        if read_only and tool in WRITES:
            return _error("torrent.read_only", "this call is read-only")
        raw_db_path = str(context["db_path"])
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
