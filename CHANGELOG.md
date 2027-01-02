# Changelog

All notable releases of **Rocko Torrent** are documented here.

## `v0.1.8`

- **Host Live Canvas Auto-Sync & Non-Clobbering Revision Bumps:** Upgrades `db.touch_host_app_state` to initialize a host-compatible `app_state` row in `data/app.sqlite3` when absent, update only `state_revision` and `updated_at_ns` without clobbering `state_json`/`last_actor_*`/`last_tool`, and guard best-effort with `try/except (sqlite3.Error, OSError)` before tool output sizing. Also notifies the host when background worker transfers finish or fail.
- **Deferred & Dirtiness-Safe Canvas Refresh (`ui/app.js`):** Hardens `onState` / `host.state.changed` live sync with `pendingSync` queueing flushed on `finally`, `focusout`, `pointerup`, and `pointercancel`, zero write-back refresh loops, and dynamic unsaved-settings preservation that never gets stuck dirty.
- **40 KiB Output Budget, ANSI Sanitization, Page-Cache Eviction & Stale Temp Cleanup:** Enforces strict UTF-8/ASCII JSON byte budgets under 40 KiB, strips ANSI escape sequences and C0/C1 control characters from external torrent/tracker/catalog metadata, adds `POSIX_FADV_DONTNEED` eviction on `>= 4 MiB` cache reads/writes, GGUF scans, and finished downloads, and prunes stale `*.tmp` / `rate-*` staging files older than 24 hours.
- **Node UI Contract Suite & Ruff CI Gate:** Adds `tests/ui.test.mjs` (`node --test tests/ui.test.mjs`) and wires both `ruff check --select E4,E7,E9,F src tests` and Node UI tests into `.github/workflows/ci.yml`.

## `v0.1.7`

- **Fast Default Bundle Verification & Error Separation:** Defaults **Verify Bundle** to fast header/shard verification mode, separates I/O errors cleanly from corrupt shard verdicts, and adds automated Linux Python 3.13 & 3.14 `pytest` CI.

## `v0.1.6`

- **Multi-Shard Bundle Verifier (`bundle_verify`):** Inspect local `.gguf`, `.safetensors`, and `.bin` model download directories for missing shard sequences (`-00001-of-00004`), zero-byte or truncated/corrupt headers, optional SHA-256 manifests (`SHA256SUMS` or JSON), portable-storage containment (`!= C:` / `/mnt/c`), and free-disk-space guardrails (`15` tools total).
- **Strict-CSP Bundle & Shard Verifier UI:** Added a Bundle & Shard Verifier panel and per-torrent **Verify Bundle** button inside **Queue & Seeding**, enforced strict Content-Security-Policy with zero inline JS/styles, and upgraded [`docs/SKILL.md`](docs/SKILL.md) with the complete Tool Side-Effect Matrix.

## `v0.1.5`

- **SSRF, libtorrent IP Filter & Concurrency Hardening:** Added libtorrent IP filter safeguards, redirect-leak protection, GGUF safety scanner hardening, and torrent remove-race guards.

## `v0.1.4`

- **DNS-Rebinding & Redirect-Safe SSRF Guard:** Validates resolved public IPs on every hop and blocks private/loopback/link-local/CGNAT targets unless `allow_localhost` is explicitly enabled for local Torznab/Prowlarr/Jackett feeds.
- **Safer Storage & GGUF Scan Controls:** Enforces `os.path.realpath` containment across `data/` and portable data-drive targets, adds 10 MiB GGUF header-read caps and symlink guards, and preserves clean SQLite/session lifecycle on Windows and Linux.

## `v0.1.3`

- **Static GGUF Safety Scan (`gguf_safety_scan`):** Inspect downloaded `.gguf` model weights for malicious Jinja2 chat-template SSTI payloads, embedded scripts, or malformed headers without executing any model runtime (`14` tools total).
- **Queue Scan Controls & Skill Guide:** One-click safety scan controls in the Canvas downloads queue, clean SQLite handle teardown (`0` `ResourceWarning`s), and complete agent documentation in [`docs/SKILL.md`](docs/SKILL.md).
