---
name: rocko-torrent
description: "Preview authorized BitTorrent sources, queue selected files, manage feeds and seeding, verify multi-shard AI model bundles, and run static GGUF safety scans."
---

# Rocko Torrent — Agent Co-Drive Skill (`rocko-torrent`)

This operational skill teaches any Agent Rocko role (Master Rocko, orchestrators, workers, and reviewers) how to co-drive **`rocko-torrent`** (`v0.1.8`) safely alongside a human user in the Canvas UI.

## Core Safety Rules

1. **Authorization & Peer Privacy:** Establish user permission before downloading or participating in BitTorrent swarms. Peers observe network addresses and uploads can occur during downloads. Default to `download_only` (stops automatically at 100%) and require separate approval for `seed_until_ratio` or `seed_forever`.
2. **Portable Storage Only (`!= C:` / `/mnt/c`):** Every destination and verification path must live on `E:` (`/mnt/e/`) or managed Rocko storage (`/var/lib/agent-rocko/models/...`, `data/downloads/...`). Paths targeting `C:`, `/mnt/c`, `..`, escaping symlinks, or protected Agent Rocko state/core folders are refused.
3. **Never Execute Untrusted Model Artifacts:** Verify multi-shard completeness, zero-byte/corrupt headers, and SHA-256 digests with `bundle_verify`, and scan `.gguf` chat templates with `gguf_safety_scan` before registering or loading any downloaded model.
4. **Optimistic Concurrency:** Supply `expected_revision` when mutating settings, feeds, or torrents. On `torrent.revision_conflict`, refresh state and retry cleanly.

## Tool Side-Effect Matrix

| Tool | Permissions | Read-Only | Disk Effect | Network Effect | SQLite Effect | Bumps `revision` |
| --- | --- | --- | --- | --- | --- | --- |
| `runtime_status` | `data.read` | Yes | None (probes imports/paths) | None | Reads settings | No |
| `preflight` | `data.read` | Yes | Reads disk free space | None | Reads settings | No |
| `bundle_verify` | `data.read`, `workspace.read` | Yes | Reads model dir, headers & optional SHA-256 | None | Reads torrent metadata if `torrent_id` used | No |
| `gguf_safety_scan` | `data.read` | Yes | Reads GGUF header/metadata only (no exec) | None | Reads torrent metadata if `torrent_id` used | No |
| `settings_get` | `data.read` | Yes | None | None | Reads `meta` | No |
| `feed_list` | `data.read` | Yes | None | None | Reads `feeds` (API keys redacted) | No |
| `search_catalogs` | `data.read`, `data.write`, `network` | No | Writes TTL cache files | Queries enabled catalogs/feeds (rate-limited) | Updates feed `last_error` on failure | No |
| `lookup_pirateface` | `data.read`, `data.write`, `network` | No | Writes TTL cache file | Queries PirateFace API | None | No |
| `parse_torrent` | `data.read`, `data.write`, `network` | No | Writes TTL cache for remote URLs/repos | Fetches `.torrent` URL or PirateFace repo if needed | None | No |
| `torrent_list` | `data.read`, `data.write`, `network` | No | None | May restart libtorrent worker for active queue items | Reads `torrents` | No |
| `torrent_add` | `data.read`, `data.write`, `network` | No | Reserves unique destination folder; worker writes pieces | Starts swarm transfer if `start_immediately: true` and engine ready | Inserts `torrents`, `meta` | **Yes** |
| `torrent_control` | `data.read`, `data.write`, `network` | No | Deletes torrent's own files only when `remove` + `delete_files: true` | Pauses/resumes/stops/starts swarm worker | Updates or deletes `torrents` row | **Yes** |
| `settings_save` | `data.read`, `data.write` | No | None | None | Updates `meta` settings | **Yes** (`settings_revision`) |
| `feed_save` | `data.read`, `data.write` | No | None | None | Upserts `feeds` row | **Yes** (`feeds_revision`) |
| `feed_delete` | `data.read`, `data.write` | No | None | None | Deletes `feeds` row | **Yes** (`feeds_revision`) |

## From Catalog to Verified Model Bundle

1. **Check Readiness & Settings:** Call `runtime_status` and `settings_get` before choosing storage. Confirm `libtorrent` readiness and managed `models_dir`/`datasets_dir` roots.
2. **Search Narrowly with Cache:** Call `search_catalogs` with `use_cache: true` (for example `{"query":"open research corpus","sources":["academictorrents","archive"],"limit":5,"use_cache":true}`). Skip catalog search when given a direct magnet, `.torrent`, or repo. For PirateFace repos, call `lookup_pirateface` with `author/model` to inspect quants and published SHA-256 digests.
3. **Preview Before Queuing:** Call `parse_torrent` with the original `source_type` and `value`. Reject unexpected executables, traversal names, and destination collisions. Match exact `selected_files` indices to the intended quant and **all** of its shards (`-00001-of-00004`, etc.). Never guess indices from a sorted UI list.
4. **Run Preflight:** Choose `model` + `hub`/`torrents` for models or `dataset` + `hf_datasets` for datasets. Call `preflight` with the category, destination, and bounded `source_input` (`<= 16384` chars). Allow headroom for temporary buffers and confirm portable storage on `E:` or `/var/lib/agent-rocko`.
5. **Queue with Explicit Policy:** Check `torrent_list` for existing matching infohashes. Call `torrent_add` with the previewed source, `category`, `destination_preset`, `selected_files`, and explicit `seeding_policy` (default `download_only`). Use `start_immediately: false` for staging.
6. **Verify Shards, Hashes & GGUF Safety:**
   - At completion, call `bundle_verify` (`{"torrent_id": "<id>", "verify_sha256": true}` or `{"path": "<dir>", "verify_sha256": true}`) to confirm every multi-shard sequence (`-00001-of-0000N`) is complete, zero files are empty or header-corrupt (`.gguf`, `.safetensors`, `.bin`), SHA-256 digests match, and portable storage + free disk space pass guardrails.
   - Call `torrent_control` (`action: "verify_hashes"`) when triggering worker-side re-verification, and call `gguf_safety_scan` by `torrent_id` or approved `.gguf` path before registering any model. Quarantine mismatches, missing shards, or suspicious templates immediately.

## Manage Existing Transfers, Settings & Feeds

- **Transfers:** Inspect peer counts and disk space before raising limits. Pause, fix the cause, and resume using the item's latest `revision`. Bound sharing with `set_policy` (`seed_until_ratio`, `target_ratio`, `max_seed_minutes`), or halt sharing with `stop_seeding`. Keep `delete_files: false` on `remove` unless file deletion was explicitly authorized.
- **Settings:** Read `settings_get`, send `expected_revision` and intended fields to `settings_save`, and verify by re-reading.
- **Custom Indexers:** Inspect `feed_list` first. Save trusted Torznab/RSS URLs, keep `allow_localhost: false` unless a permitted local indexer (e.g. Prowlarr `9696`, Jackett `9117`) is explicitly authorized, and never put API keys inside URLs (pass `api_key` separately).

## Role-Specific Guidance

- **Orchestrators:** Check `runtime_status`, `preflight`, and `torrent_list` before dispatching download work. Always require both `bundle_verify` (`status == "valid"`) and `gguf_safety_scan` (`status == "clean"` for GGUF models) as completion gates before handing a model directory to inference or training apps.
- **Workers:** Preview with `parse_torrent`, select complete shard sets, enforce `download_only` unless authorized otherwise, and pass `expected_revision` on every update. Never attempt writes to `C:` or `/mnt/c`.
- **Reviewers:** Strictly read-only auditing uses `runtime_status`, `preflight`, `bundle_verify`, `gguf_safety_scan`, `settings_get`, and `feed_list`. None of these mutate disk, queue state, or revisions.

## Distilled Engineering Lessons

- **Shard Completeness Catches Silent Partial Loads:** Multi-shard GGUF and safetensors downloads (`-00001-of-00004`) can report 100% on a mis-selected subset of files; always verify contiguous `1..N` shard sequences and tensor header offsets with `bundle_verify` before loading.
- **Fail Closed on Symlinks & Hidden Paths:** Both `gguf_safety_scan` and `bundle_verify` walk with `follow_symlinks=False`, verify `os.lstat` regular files, and refuse symlinked model files or path escapes out of portable roots.
- **Separate Engine DB from Host State:** High-frequency queue updates live in `torrents.sqlite3` (never locking host `app.sqlite3`), while bumping host `app_state.state_revision` cleanly on user-visible mutations.

## Input Reference

Send one closed JSON object per call (`additionalProperties: false`). A `?` marks optional keys (omit `?` on the wire). Empty braces `{}` mean no inputs.

### runtime_status
Report engine readiness, folders and manual setup steps (installs nothing).
`{}`

### preflight
Check a destination, free space and engine readiness before adding.
`{destination_dir?:text<=500, category?:model|dataset|media|files, source_input?:text<=16384}`

### search_catalogs
Search public torrent catalogs and configured feeds (cached, rate limited).
`{query:text<=200, sources?:[pirateface|nostrface|academictorrents|archive|custom_feeds]<=5, limit?:integer 1..50, use_cache?:boolean}`

### lookup_pirateface
PirateFace magnet, quants and SHA-256 manifest for an author/model repo.
`{repo:text<=200}`

### parse_torrent
Preview a magnet, .torrent (base64 or URL) or model repo before downloading.
`{source_type:magnet|torrent_base64|torrent_url|pirateface|repo, value:text<=1400000}`

### torrent_add
Queue a torrent with category, destination and seeding policy; starts if the engine is ready.
`{source_type:magnet|torrent_base64|torrent_url|pirateface|repo, value:text<=1400000, category:model|dataset|media|files, destination_preset?:torrents|hub|lora|omni|tts|hf_datasets|media|downloads, destination_dir?:text<=500, slug?:text<=80, seeding_policy?:download_only|seed_until_ratio|seed_forever, target_ratio?:number 0.1..100, max_seed_minutes?:integer 0..525600, selected_files?:[integer 0..100000]<=1000, start_immediately?:boolean}`

### torrent_list
Queue state: progress, speeds, peers, ratio, policy, destination and SHA-256 status.
`{status_filter?:text<=20, category_filter?:text<=20, offset?:integer 0..100000, limit?:integer 1..100}`

### torrent_control
Pause, resume, stop or start seeding, set policy, verify hashes or remove a torrent.
`{torrent_id:text<=32, action:pause|resume|stop_seeding|start_seeding|set_policy|verify_hashes|remove, expected_revision?:integer 0..9007199254740992, seeding_policy?:download_only|seed_until_ratio|seed_forever, target_ratio?:number 0.1..100, max_seed_minutes?:integer 0..525600, delete_files?:boolean}`

### settings_get
Read global defaults and limits.
`{}`

### settings_save
Update global defaults and limits (optimistic revision check).
`{expected_revision:integer 0..9007199254740992, default_seeding_policy?:download_only|seed_until_ratio|seed_forever, default_target_ratio?:number 0.1..100, default_max_seed_minutes?:integer 0..525600, max_download_kbps?:integer 0..10000000, max_upload_kbps?:integer 0..10000000, max_active_downloads?:integer 1..20, default_model_preset?:torrents|hub|lora|omni|tts, custom_media_dir?:text<=500, custom_files_dir?:text<=500, enable_dht?:boolean, cache_ttl_seconds?:integer 60..604800}`

### feed_list
List custom Torznab and RSS indexers (API keys are never returned).
`{}`

### feed_save
Add or update a Torznab or RSS indexer.
`{feed_id?:text<=32, expected_revision?:integer 0..9007199254740992, name:text<=80, kind:torznab|rss, url:text<=1000, api_key?:text<=200, enabled?:boolean, allow_localhost?:boolean}`

### feed_delete
Delete a custom indexer.
`{feed_id:text<=32, expected_revision?:integer 0..9007199254740992}`

### gguf_safety_scan
Validate downloaded GGUF header and scan metadata strings for unsafe template or code payloads without executing them.
`{path?:text<=1000, torrent_id?:text<=32}`

### bundle_verify
Verify a local AI model download directory (`.gguf`, `.safetensors`, `.bin`) for multi-shard sequence completeness (`-00001-of-0000N`), zero-byte/corrupt headers, optional SHA-256 manifest verification, portable-storage enforcement (`!= C:` / `/mnt/c`), and free-disk-space threshold.
`{path?:text<=1000, torrent_id?:text<=32, verify_sha256?:boolean, sha256_manifest_path?:text<=1000, min_free_gb?:number 0..100000}`
