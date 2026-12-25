"""Seeding policy decisions (pure functions)."""
from __future__ import annotations

POLICIES = ("download_only", "seed_until_ratio", "seed_forever")


def ratio(uploaded: int, size: int) -> float:
    return round(uploaded / size, 3) if size > 0 else 0.0


def should_stop(policy: str, uploaded: int, size: int, target_ratio: float,
                seed_seconds: float, max_seed_minutes: int) -> bool:
    """True when a finished torrent must stop uploading."""
    if policy == "seed_forever":
        return False
    if policy == "seed_until_ratio":
        if max_seed_minutes > 0 and seed_seconds >= max_seed_minutes * 60:
            return True
        return size > 0 and uploaded / size >= target_ratio
    return True  # download_only, and anything unrecognised
