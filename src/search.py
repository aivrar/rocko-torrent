"""Fan a query out to the enabled catalogs; one failing source never fails the rest."""
from __future__ import annotations

import connectors

SOURCES = ("pirateface", "nostrface", "academictorrents", "archive", "custom_feeds")


def run(ctx: connectors.Ctx, query: str, sources: list, limit: int, feeds: list):
    results, status, errors = [], [], {}
    for source in sources or SOURCES:
        found, message, cached = [], "", False
        try:
            if source == "custom_feeds":
                failures = []
                enabled = [f for f in feeds if f.get("enabled", True)]
                for feed in enabled:
                    try:
                        found += connectors.search_feed(ctx, feed, query, limit)
                        cached = cached or ctx.cached
                        errors[feed["id"]] = ""
                    except Exception as exc:
                        errors[feed["id"]] = _describe(exc)
                        failures.append(f"{feed['name']}: {errors[feed['id']]}")
                message = "; ".join(failures) or ("" if enabled else "no feeds configured")
                ok = not failures
            else:
                found = getattr(connectors, {
                    "pirateface": "search_pirateface", "nostrface": "search_nostrface",
                    "academictorrents": "search_academic", "archive": "search_archive",
                }[source])(ctx, query, limit)
                cached = any(i["cached"] for i in found)
                ok = True
        except Exception as exc:
            ok, message = False, _describe(exc)
        results += found[:limit]
        status.append({"source": source, "ok": ok, "count": len(found[:limit]),
                       "cached": cached, "message": message[:200]})
    unique = {}
    for item in results:
        unique.setdefault(item["infohash"] or item["id"], item)
    ordered = sorted(unique.values(), key=lambda i: -i["seeders"])
    return ordered[:limit], status, errors


def _describe(exc: Exception) -> str:
    if isinstance(exc, (connectors.FetchError, connectors.mg.SourceError)):
        return str(exc)[:160]
    return f"unexpected response ({type(exc).__name__})"
