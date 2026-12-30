"""Strict pure-Python bencode, safe for untrusted .torrent data."""
from __future__ import annotations

MAX_DEPTH = 100  # v2 "file tree" nests one level per directory
MAX_ITEMS = 400_000


class BencodeError(ValueError):
    pass


def _decode(data: bytes, pos: int, depth: int, budget: list) -> tuple:
    if depth > MAX_DEPTH:
        raise BencodeError("nesting too deep")
    budget[0] -= 1
    if budget[0] < 0:
        raise BencodeError("too many items")
    head = data[pos : pos + 1]
    if head == b"i":
        end = data.find(b"e", pos + 1)
        raw = data[pos + 1 : end]
        digits = raw[1:] if raw.startswith(b"-") else raw
        if end < 0 or len(raw) > 20 or not digits.isdigit() or raw == b"-0" \
                or (digits.startswith(b"0") and len(digits) > 1):
            raise BencodeError("invalid integer")
        return int(raw), end + 1
    if head.isdigit():
        colon = data.find(b":", pos, pos + 12)
        if colon < 0 or not data[pos:colon].isdigit():
            raise BencodeError("invalid string length")
        end = colon + 1 + int(data[pos:colon])
        if end > len(data):
            raise BencodeError("truncated string")
        return data[colon + 1 : end], end
    if head in (b"l", b"d"):
        out: list = []
        pos += 1
        while data[pos : pos + 1] != b"e":
            if pos >= len(data):
                raise BencodeError("truncated container")
            value, pos = _decode(data, pos, depth + 1, budget)
            out.append(value)
        if head == b"l":
            return out, pos + 1
        keys = out[0::2]
        if len(out) % 2 or not all(isinstance(k, bytes) for k in keys) or len(set(keys)) != len(keys):
            raise BencodeError("invalid dictionary")
        return dict(zip(keys, out[1::2])), pos + 1
    raise BencodeError("invalid token")


def decode(data: bytes):
    value, end = _decode(data, 0, 0, [MAX_ITEMS])
    if end != len(data):
        raise BencodeError("trailing data")
    return value


def raw_value(data: bytes, key: bytes) -> bytes | None:
    """Exact bytes of a top-level dictionary value (needed to hash `info`)."""
    if data[:1] != b"d":
        raise BencodeError("not a dictionary")
    pos = 1
    budget = [MAX_ITEMS]
    while pos < len(data) and data[pos : pos + 1] != b"e":
        name, pos = _decode(data, pos, 1, budget)
        if not isinstance(name, bytes):
            raise BencodeError("invalid dictionary")
        start = pos
        _, pos = _decode(data, pos, 1, budget)
        if name == key:
            return data[start:pos]
    return None


def encode(value) -> bytes:
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, str):
        value = value.encode()
    if isinstance(value, bytes):
        return b"%d:%s" % (len(value), value)
    if isinstance(value, list):
        return b"l" + b"".join(map(encode, value)) + b"e"
    if isinstance(value, dict):
        items = sorted((k.encode() if isinstance(k, str) else k, v) for k, v in value.items())
        return b"d" + b"".join(encode(k) + encode(v) for k, v in items) + b"e"
    raise BencodeError("unsupported type")
