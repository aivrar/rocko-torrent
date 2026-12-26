"""Bounded GGUF header and metadata safety inspection; never evaluates templates."""
from __future__ import annotations
import re
import struct
MAX_FILE = 64 << 20
MAX_STRING = 1 << 20
MAX_METADATA = 100_000
MAX_ARRAY = 100_000
class InvalidGGUF(ValueError): pass
class Reader:
    def __init__(self, data): self.data, self.pos = data, 0
    def take(self, n):
        if n < 0 or n > len(self.data) - self.pos: raise InvalidGGUF("truncated metadata")
        out = self.data[self.pos:self.pos+n]; self.pos += n; return out
    def unpack(self, fmt): return struct.unpack("<" + fmt, self.take(struct.calcsize("<" + fmt)))[0]
    def string(self):
        size = self.unpack("Q")
        if size > MAX_STRING: raise InvalidGGUF("metadata string exceeds limit")
        try: return self.take(size).decode("utf-8")
        except UnicodeDecodeError as exc: raise InvalidGGUF("metadata string is not UTF-8") from exc
_FIXED = {0:"B", 1:"b", 2:"H", 3:"h", 4:"I", 5:"i", 6:"f", 7:"?", 10:"Q", 11:"q", 12:"d"}
def _value(r, kind, strings):
    if kind == 8:
        strings.append(r.string()); return
    if kind == 9:
        item_type, count = r.unpack("I"), r.unpack("Q")
        if item_type == 9 or count > MAX_ARRAY: raise InvalidGGUF("invalid metadata array")
        for _ in range(count): _value(r, item_type, strings)
        return
    fmt = _FIXED.get(kind)
    if fmt is None: raise InvalidGGUF("unknown metadata value type")
    r.take(struct.calcsize("<" + fmt))
_PATTERNS = (("template_expression", re.compile(r"{{|{%|\$\{", re.I)),
             ("process_or_shell", re.compile(r"(?:os\.(?:system|popen|exec)|subprocess\.|child_process|\b(?:bash|sh|powershell)\s+-c\b|\beval\s*\(|\bexec\s*\()", re.I)),
             ("dynamic_import", re.compile(r"(?:__import__|importlib\.import_module|require\s*\()", re.I)))
def scan(path):
    with open(path, "rb") as f: data = f.read(MAX_FILE + 1)
    if len(data) > MAX_FILE: return {"valid_gguf": False, "suspicious": True, "status": "rejected", "metadata_keys": [], "findings": ["file_too_large"]}
    keys, strings = [], []
    try:
        r = Reader(data)
        if r.take(4) != b"GGUF": raise InvalidGGUF("bad magic")
        version = r.unpack("I")
        if version not in (2, 3): raise InvalidGGUF("unsupported GGUF version")
        tensor_count, metadata_count = r.unpack("Q"), r.unpack("Q")
        if tensor_count > 10_000_000 or metadata_count > MAX_METADATA: raise InvalidGGUF("header count exceeds limit")
        for _ in range(metadata_count):
            key = r.string(); kind = r.unpack("I"); keys.append(key); strings.append(key); _value(r, kind, strings)
    except (InvalidGGUF, struct.error) as exc:
        return {"valid_gguf": False, "suspicious": True, "status": "rejected", "metadata_keys": keys[:100], "findings": [str(exc)[:80]]}
    findings = sorted({name for value in strings for name, pattern in _PATTERNS if pattern.search(value)})
    if any("chat_template" in key.lower() for key in keys) and "template_expression" in findings: findings.append("chat_template_expression")
    findings = sorted(set(findings))[:20]
    return {"valid_gguf": True, "suspicious": bool(findings), "status": "suspicious" if findings else "clean", "metadata_keys": keys[:100], "findings": findings}
