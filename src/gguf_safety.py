"""Bounded streaming GGUF header and metadata safety inspection; never evaluates templates."""
from __future__ import annotations
import re
import struct

import verify

MAX_HEADER_BYTES = 128 << 20
MAX_STRING = 1 << 20
MAX_METADATA = 100_000
MAX_ARRAY = 2_000_000
MAX_COLLECTED_STRINGS = 50_000
_VOCAB_ARRAY_KEYS = frozenset({"tokenizer.ggml.tokens", "tokenizer.ggml.merges"})


class InvalidGGUF(ValueError):
    pass


class StreamReader:
    def __init__(self, stream, max_bytes: int = MAX_HEADER_BYTES):
        self.stream = stream
        self.max_bytes = max_bytes
        self.consumed = 0

    def take(self, n: int) -> bytes:
        if n < 0 or self.consumed + n > self.max_bytes:
            raise InvalidGGUF("header exceeds limit")
        data = self.stream.read(n)
        if len(data) != n:
            raise InvalidGGUF("truncated metadata")
        self.consumed += n
        return data

    def skip(self, n: int) -> None:
        if n < 0 or self.consumed + n > self.max_bytes:
            raise InvalidGGUF("header exceeds limit")
        remaining = n
        while remaining > 0:
            chunk = self.stream.read(min(remaining, 1 << 20))
            if not chunk:
                raise InvalidGGUF("truncated metadata")
            self.consumed += len(chunk)
            remaining -= len(chunk)

    def unpack(self, fmt: str):
        return struct.unpack("<" + fmt, self.take(struct.calcsize("<" + fmt)))[0]

    def string(self, *, decode: bool = True) -> str:
        size = self.unpack("Q")
        if size > MAX_STRING:
            raise InvalidGGUF("metadata string exceeds limit")
        if not decode:
            self.skip(size)
            return ""
        try:
            return self.take(size).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidGGUF("metadata string is not UTF-8") from exc


_FIXED = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "?", 10: "Q", 11: "q", 12: "d"}


def _collect(entries: list[tuple[str, str]], key: str, value: str) -> None:
    if len(entries) >= MAX_COLLECTED_STRINGS:
        raise InvalidGGUF("metadata string count exceeds limit")
    entries.append((key, value))


def _value(r: StreamReader, kind: int, entries: list[tuple[str, str]], key: str, *, collect_strings: bool = True) -> None:
    if kind == 8:
        val = r.string(decode=collect_strings)
        if collect_strings:
            _collect(entries, key, val)
        return
    if kind == 9:
        item_type, count = r.unpack("I"), r.unpack("Q")
        if item_type == 9 or count > MAX_ARRAY:
            raise InvalidGGUF("invalid metadata array")
        if item_type in _FIXED:
            r.skip(count * struct.calcsize("<" + _FIXED[item_type]))
            return
        if item_type == 8:
            if collect_strings and len(entries) + count > MAX_COLLECTED_STRINGS:
                raise InvalidGGUF("metadata string count exceeds limit")
            for _ in range(count):
                val = r.string(decode=collect_strings)
                if collect_strings:
                    _collect(entries, key, val)
            return
        raise InvalidGGUF("unknown metadata value type")
    fmt = _FIXED.get(kind)
    if fmt is None:
        raise InvalidGGUF("unknown metadata value type")
    r.skip(struct.calcsize("<" + fmt))


_TEMPLATE_EXPR = re.compile(r"{{|{%|\$\{", re.I)
_UNSAFE_CHAT_TEMPLATE = re.compile(
    r"__(?:class|mro|subclasses|globals|builtins|import|init|dict|getattribute|bases|code|closure|reduce|reduce_ex|new)__"
    r"|_TemplateReference__"
    r"|\b(?:cycler|lipsum|joiner|namespace)\b\s*(?:\.|\[|\()"
    r"|\|\s*attr\s*\("
    r"|\|\s*map\s*\(\s*['\"]attr['\"]"
    r"|(?:\\x[0-9a-f]{2}|\\u[0-9a-f]{4}|\\U[0-9a-f]{8})"
    r"|['\"][^'\"]*['\"]\s*[~+]\s*['\"][^'\"]*['\"]"
    r"|\{\{\s*\d+\s*[\*\/+-]\s*\d+\s*\}\}"
    r"|<\s*(?:/\s*)?script\b|javascript\s*:",
    re.I,
)
_EXEC_PATTERNS = (
    (
        "process_or_shell",
        re.compile(
            r"(?:os\.(?:system|popen|exec)|subprocess\.|child_process|\b(?:bash|sh|powershell)\s+-c\b|\beval\s*\(|\bexec\s*\()",
            re.I,
        ),
    ),
    ("dynamic_import", re.compile(r"(?:__import__|importlib\.import_module|require\s*\()", re.I)),
)


def scan(path) -> dict:
    keys: list[str] = []
    entries: list[tuple[str, str]] = []
    try:
        with open(path, "rb", buffering=1 << 20) as f:
            r = StreamReader(f, MAX_HEADER_BYTES)
            if r.take(4) != b"GGUF":
                raise InvalidGGUF("bad magic")
            version = r.unpack("I")
            if version not in (2, 3):
                raise InvalidGGUF("unsupported GGUF version")
            tensor_count, metadata_count = r.unpack("Q"), r.unpack("Q")
            if tensor_count > 10_000_000 or metadata_count > MAX_METADATA:
                raise InvalidGGUF("header count exceeds limit")
            for _ in range(metadata_count):
                key = r.string()
                kind = r.unpack("I")
                keys.append(key)
                _collect(entries, key, key)
                _value(r, kind, entries, key, collect_strings=(key not in _VOCAB_ARRAY_KEYS))
            verify.release_file_cache(f)
    except (InvalidGGUF, struct.error, OSError) as exc:
        return {
            "valid_gguf": False,
            "suspicious": True,
            "status": "rejected",
            "metadata_keys": keys[:100],
            "findings": [str(exc)[:80] or type(exc).__name__],
        }
    found: set[str] = set()
    for key, value in entries:
        is_chat_tpl = "chat_template" in key.lower()
        for name, pattern in _EXEC_PATTERNS:
            if pattern.search(value):
                found.add(name)
        if is_chat_tpl:
            if _UNSAFE_CHAT_TEMPLATE.search(value):
                found.add("chat_template_expression")
        else:
            if _TEMPLATE_EXPR.search(value):
                found.add("template_expression")
    findings = sorted(found)[:20]
    return {
        "valid_gguf": True,
        "suspicious": bool(findings),
        "status": "suspicious" if findings else "clean",
        "metadata_keys": keys[:100],
        "findings": findings,
    }
