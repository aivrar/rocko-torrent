---
name: rocko-torrent
description: "Preview authorized BitTorrent sources, queue selected files, manage feeds and seeding, and verify model downloads."
---

# Rocko Torrent

## From catalog to verified model

1. Establish permission to download and participate in peer transfer. Peers can see network addresses and uploads may occur during download. Use download_only to stop at completion. Obtain separate authorization for continued seeding. Check runtime_status and settings_get before choosing storage.
2. Search with a narrow query and cached results. For example send {"query":"open research corpus","sources":["academictorrents","archive"],"limit":5,"use_cache":true} to search_catalogs. Respect host rate limits and wait after throttling. Skip catalog discovery when a direct source is supplied. For a PirateFace repository use lookup_pirateface with the owner and model separated by a slash. Compare quantization, size and SHA-256 with a trusted publisher.
3. Call parse_torrent with the original source type and value. Reject unexpected executables, traversal names and destination collisions. Match exact file indices to the intended quant and all its shards. If metadata is incomplete, defer selection. Never guess indices from a sorted UI.
4. Choose model and hub for a compatible hub model or dataset and hf_datasets for a dataset. Use preflight with the category, approved destination and source when it fits. Omit oversized source_input and validate it separately via parse_torrent. Allow space for temporary data. If storage fails, choose another authorized location or pause.
5. Check torrent_list for an existing matching transfer. Send torrent_add with the previewed source, category, preset, selected_files and explicit policy. Set start_immediately false for staging. Inspect the queue ID, destination and policy before resume. Page by offset and limit. After a timeout reconcile by source and destination before adding again.
6. At completion request verify_hashes via torrent_control. Compare the result with the trusted manifest and call gguf_safety_scan by torrent_id or approved path for GGUF files. Quarantine mismatches or unsafe metadata and withhold model registration. A clean static scan cannot establish provenance.

## Manage existing transfers

For stalls inspect peer count and space before changing limits. Pause the affected item, correct the cause and resume using its latest revision. To bound approved sharing use set_policy with seed_until_ratio, target_ratio and max_seed_minutes, then verify the resulting policy. Use stop_seeding when sharing must cease. For authorized queue removal keep delete_files false unless file deletion was separately requested.

Change global defaults only for a persistent request. Read settings_get, send the current revision and intended changes to settings_save and verify by rereading. On conflict rebuild from current values. Avoid changing DHT or host access to work around a failed search.

For a custom indexer check feed_list for duplicates. Save a trusted URL with the correct kind and keep allow_localhost false unless a specific local service is authorized. Use secure credential entry and never echo keys or embed them in URLs. Test an enabled feed with sources restricted to custom_feeds. For updates or approved deletion use the current feed ID and revision and verify the resulting list.

## Input reference

Send one closed JSON object per call. In the signatures below, a question mark marks an optional key. All other keys are required. Omit the question marks on the wire. Brackets denote arrays, ≤ limits item or character counts, two dots give inclusive bounds and vertical bars separate choices. Send enum labels as strings and numeric resolutions as integers. Empty braces mean no inputs.

### runtime_status

Report engine readiness, folders and manual setup steps (installs nothing).

`{}`

### preflight

Check a destination, free space and engine readiness before adding.

`{destination_dir?:text≤500, category?:model|dataset|media|files, source_input?:text≤16384}`

### search_catalogs

Search public torrent catalogs and configured feeds (cached, rate limited).

`{query:text≤200, sources?:[pirateface|nostrface|academictorrents|archive|custom_feeds]≤5, limit?:integer 1..50, use_cache?:boolean}`

### lookup_pirateface

PirateFace magnet, quants and SHA-256 manifest for an author/model repo.

`{repo:text≤200}`

### parse_torrent

Preview a magnet, .torrent (base64 or URL) or model repo before downloading.

`{source_type:magnet|torrent_base64|torrent_url|pirateface|repo, value:text≤1400000}`

### torrent_add

Queue a torrent with category, destination and seeding policy; starts if the engine is ready.

`{source_type:magnet|torrent_base64|torrent_url|pirateface|repo, value:text≤1400000, category:model|dataset|media|files, destination_preset?:torrents|hub|lora|omni|tts|hf_datasets|media|downloads, destination_dir?:text≤500, slug?:text≤80, seeding_policy?:download_only|seed_until_ratio|seed_forever, target_ratio?:number 0.1..100, max_seed_minutes?:integer 0..525600, selected_files?:[integer 0..100000]≤1000, start_immediately?:boolean}`

### torrent_list

Queue state: progress, speeds, peers, ratio, policy, destination and SHA-256 status.

`{status_filter?:text≤20, category_filter?:text≤20, offset?:integer 0..100000, limit?:integer 1..100}`

### torrent_control

Pause, resume, stop or start seeding, set policy, verify hashes or remove a torrent.

`{torrent_id:text≤32, action:pause|resume|stop_seeding|start_seeding|set_policy|verify_hashes|remove, expected_revision?:integer 0..9007199254740992, seeding_policy?:download_only|seed_until_ratio|seed_forever, target_ratio?:number 0.1..100, max_seed_minutes?:integer 0..525600, delete_files?:boolean}`

### settings_get

Read global defaults and limits.

`{}`

### settings_save

Update global defaults and limits (optimistic revision check).

`{expected_revision:integer 0..9007199254740992, default_seeding_policy?:download_only|seed_until_ratio|seed_forever, default_target_ratio?:number 0.1..100, default_max_seed_minutes?:integer 0..525600, max_download_kbps?:integer 0..10000000, max_upload_kbps?:integer 0..10000000, max_active_downloads?:integer 1..20, default_model_preset?:torrents|hub|lora|omni|tts, custom_media_dir?:text≤500, custom_files_dir?:text≤500, enable_dht?:boolean, cache_ttl_seconds?:integer 60..604800}`

### feed_list

List custom Torznab and RSS indexers (API keys are never returned).

`{}`

### feed_save

Add or update a Torznab or RSS indexer.

`{feed_id?:text≤32, expected_revision?:integer 0..9007199254740992, name:text≤80, kind:torznab|rss, url:text≤1000, api_key?:text≤200, enabled?:boolean, allow_localhost?:boolean}`

### feed_delete

Delete a custom indexer.

`{feed_id:text≤32, expected_revision?:integer 0..9007199254740992}`

### gguf_safety_scan

Validate downloaded GGUF header and scan metadata strings for unsafe template or code payloads without executing them.

`{path?:text≤1000, torrent_id?:text≤32}`
