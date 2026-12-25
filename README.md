# Rocko Torrent

Tier 2 Rocko App for downloading BitTorrent files and AI model torrents, with optional seeding.
Only download and share content you have the right to.

## Setup
Python 3.13.2 with `libtorrent==2.1.3` and `websockets==15.0.1`. Without libtorrent you can still
search, preview and queue; `runtime_status` and `preflight` say what is missing.

## Adding a torrent
Use a magnet link, a `.torrent` file (base64) or URL, `author/model`, or `pirateface://author/model`.

| Category | Folder (a per-torrent subfolder is added) |
|---|---|
| `model` | `/var/lib/agent-rocko/models/{torrents,hub,lora,omni,tts}` |
| `dataset` | `/var/lib/agent-rocko/models/hf_datasets` |
| `media`, `files` | app `data/downloads/`, or your folder on `E:` |

Custom folders must be on `E:` (`E:\...` or `/mnt/e/...`), under Rocko's `models`, or under this
app's `data/downloads`. `C:`, `..` and symlink escapes are refused.

## Seeding
- `download_only` (default): stops at 100%. BitTorrent still uploads pieces while downloading.
- `seed_until_ratio`: stops at `target_ratio`, or after `max_seed_minutes` if that is above 0.
- `seed_forever`: until you pause or stop it.

Downloads and seeding run in a background worker that exits after 60 s with nothing to do.
It does not restart by itself after a reboot; opening the queue (`torrent_list`) resumes it.

SHA-256 is checked only for files with a published hash (PirateFace). Other torrents rely on
BitTorrent piece hashes.

## Search
Public APIs, the NostrFace relay, the AcademicTorrents database dump (cached 24 h), Internet
Archive, and your Torznab/RSS feeds. No HTML scraping; at least 1 s between requests to a host.

Feed API keys are stored unencrypted in the app database and never returned by any tool. Private
network addresses are refused; `allow_localhost` permits loopback only (local Prowlarr/Jackett).

## Tests
`python -m pytest -v rocko-torrent/tests` (offline).
