<div align="center">
  <a href="https://agentrocko.com/">
    <img src="docs/assets/hero.png" alt="Rocko Torrent — Official Agent Rocko App" width="100%" />
  </a>

  <h1>Rocko Torrent</h1>

  <p><strong>BitTorrent & open-weight AI model downloader for Agent Rocko: PirateFace, NostrFace NIP-35, AcademicTorrents, Internet Archive, Torznab/RSS, standalone magnets, and optional seeding.</strong></p>

  <p>
    <a href="https://github.com/aivrar/rocko-torrent/releases/latest"><img src="https://img.shields.io/github/v/release/aivrar/rocko-torrent?style=flat-square&color=3159ff" alt="Latest Release" /></a>
    <a href="https://github.com/aivrar/AgentRocko"><img src="https://img.shields.io/badge/Agent%20Rocko-App%20v1.5-3159ff?style=flat-square" alt="Agent Rocko App" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-22c55e?style=flat-square" alt="MIT License" /></a>
    <a href="https://github.com/aivrar/rocko-torrent/wiki"><img src="https://img.shields.io/badge/docs-Wiki-0ea5e9?style=flat-square" alt="App Wiki" /></a>
  </p>

  <p>
    <a href="https://github.com/aivrar/AgentRocko"><strong>Agent Rocko Hub</strong></a> ·
    <a href="https://agentrocko.com/"><strong>Website</strong></a> ·
    <a href="https://agentrocko.com/manual/"><strong>User Manual</strong></a> ·
    <a href="https://github.com/aivrar/rocko-torrent/wiki"><strong>App Wiki</strong></a> ·
    <a href="https://github.com/aivrar/rocko-torrent/releases"><strong>Releases (<code>v0.1.6</code>)</strong></a> ·
    <a href="https://agentrocko.com/projects/#rocko-apps"><strong>All 12 Rocko Apps</strong></a>
  </p>
</div>

---

## What's New in `v0.1.6` (Bundle & Multi-Shard Model Verifier)

- **Multi-Shard Bundle Verifier (`bundle_verify`):** Inspect local `.gguf`, `.safetensors`, and `.bin` model download directories for missing shard sequences (`-00001-of-00004`), zero-byte or truncated/corrupt headers, optional SHA-256 manifests (`SHA256SUMS` or JSON), portable-storage containment (`!= C:` / `/mnt/c`), and free-disk-space guardrails (`15` tools total).
- **Strict-CSP Bundle & Shard Verifier UI:** Added a crisp Bundle & Shard Verifier panel and per-torrent **Verify Bundle** button inside **Queue & Seeding**, enforced strict Content-Security-Policy with zero inline JS/styles, and upgraded [`docs/SKILL.md`](docs/SKILL.md) with the complete Tool Side-Effect Matrix.

## What's New in `v0.1.4` (Security, SSRF & Sandbox Hardening)

- **DNS-Rebinding & Redirect-Safe SSRF Guard:** Validates resolved public IPs on every hop and blocks private/loopback/link-local/CGNAT targets unless `allow_localhost` is explicitly enabled for local Torznab/Prowlarr/Jackett feeds.
- **Safer Storage & GGUF Scan Controls:** Enforces `os.path.realpath` containment across `data/` and `E:` targets, adds 10 MiB GGUF header-read caps and symlink guards, and preserves clean SQLite/session lifecycle on Windows and Linux.

## What's New in `v0.1.3` (Post-Download GGUF Safety Scanner)

- **Static GGUF Safety Scan (`gguf_safety_scan`):** Inspect downloaded `.gguf` model weights for malicious Jinja2 chat-template SSTI payloads, embedded scripts, or malformed headers without executing any model runtime (`14` tools total).
- **Queue Scan Controls & Skill Guide:** One-click safety scan controls in the Canvas downloads queue, clean SQLite handle teardown (`0` `ResourceWarning`s), and complete agent documentation in [`docs/SKILL.md`](docs/SKILL.md).

## What It Does

**Rocko Torrent** (`v0.1.1`) is a Tier 2 [**Agent Rocko**](https://github.com/aivrar/AgentRocko) app for searching and downloading open-weight AI models, datasets, and general BitTorrent files with optional seeding and strict portable-storage safety. *Only download and share content you have the right to.*

- **AI Model & Open Archive Search:** Built-in connectors for **PirateFace**, **NostrFace** (NIP-35 relay), **AcademicTorrents** (24 h cached database), **Internet Archive**, and custom **Torznab/RSS** feeds (no HTML scraping; rate-limited ≥ 1 s per host; SSRF-protected with optional `allow_localhost` for Prowlarr/Jackett).
- **Direct Add Without Search:** Paste any standalone `magnet:?` URI, `.torrent` file/URL, `author/model`, or `pirateface://author/model`.
- **Optional Seeding Policies:** Choose `download_only` (default — stops at 100%), `seed_until_ratio` (stops at target ratio or max seed minutes), or `seed_forever`.
- **Safe Portable Storage & Integrity:** Models route directly into Agent Rocko's models tree, datasets into `hf_datasets`, and general media/files into `data/downloads/` or a validated folder on `E:`. `C:`, `..`, and symlink escapes are refused; SHA-256 is verified for files with published hashes (PirateFace).

## Install in Agent Rocko

1. Download or launch [**Agent Rocko**](https://github.com/aivrar/AgentRocko/releases/latest) ([agentrocko.com](https://agentrocko.com/)).
2. Open **Apps → Discover**, search `rocko-torrent` (or `topic:agent-rocko-app`), and click **Install**.
3. Click **Open in Canvas** to search model catalogs, paste magnet links, or manage seeding.

## Storage & Runtime

- **Runtime:** Portable Python 3.13 with `libtorrent==2.1.3` and `websockets==15.0.1`. Without `libtorrent`, search, preview, and queue management still work (`runtime_status` and `preflight` report any missing runtime).
- **Destination folders:**
  - `model` → `/var/lib/agent-rocko/models/{torrents,hub,lora,omni,tts}`
  - `dataset` → `/var/lib/agent-rocko/models/hf_datasets`
  - `media`, `files` → app `data/downloads/`, or your chosen folder on `E:`

## Agent Tools Exposed

`runtime_status`, `preflight`, `search_catalogs`, `lookup_pirateface`, `parse_torrent`, `torrent_add`, `torrent_list`, `torrent_control`, `settings_get`, `settings_save`, `feed_list`, `feed_save`, `feed_delete`, `gguf_safety_scan`, `bundle_verify`.

## Offline Tests

```bash
python -m pytest -v tests
```

---

## Part of the Agent Rocko Ecosystem

This app is built for [**Agent Rocko**](https://github.com/aivrar/AgentRocko) — an open-source, MIT-licensed local-first multi-agent AI desktop workspace for Windows and Linux. Install any official app directly from **Apps → Discover** (`topic:agent-rocko-app`) or any official skill pack from **Work → Role Packs** (`topic:agent-rocko-skill`).

### Official MIT Rocko Apps (12 Apps)

| Project | Version | What It Does | Links |
| --- | --- | --- | --- |
| [**Agent Rocko**](https://github.com/aivrar/AgentRocko) | **Core Hub** | Local-first multi-agent AI desktop workspace (Windows & Linux), Canvas apps, Role/Skill Packs & GPU creative studios | [Website](https://agentrocko.com/) · [Wiki](https://github.com/aivrar/AgentRocko/wiki) · [Windows `.exe`](https://github.com/aivrar/AgentRocko/releases/latest) |
| [**Rocko App Manager**](https://github.com/aivrar/rocko-app-manager) | `v1.2.2` | Starter hub & visual App Builder — pin apps, wrap GitHub repos, design `rocko-app.json` blueprints | [Wiki](https://github.com/aivrar/rocko-app-manager/wiki) · [Releases](https://github.com/aivrar/rocko-app-manager/releases) |
| [**Rocko DAW**](https://github.com/aivrar/rocko-daw) | `v0.4.1` | AI-native multi-track DAW — tactile piano roll, live stereo oscilloscope & FFT, per-track FX rack, FluidSynth WAV synthesis, Overtone 48 kHz mastering & ACE-Step 1.5 | [Wiki](https://github.com/aivrar/rocko-daw/wiki) · [Releases](https://github.com/aivrar/rocko-daw/releases) |
| [**Rocko 3D Studio**](https://github.com/aivrar/rocko-3d-studio) | `v0.4.2` | 3D Asset Factory — WebGL2 Cook-Torrance PBR viewport, shared `ashen_core` rendering, opt-in installers (`TRELLIS.2`, `TripoSR`, `UniRig`, `Hunyuan3D-2`, `HY-Motion-1.0`, `nerfstudio`) & procedural meshes | [Wiki](https://github.com/aivrar/rocko-3d-studio/wiki) · [Releases](https://github.com/aivrar/rocko-3d-studio/releases) |
| [**Rocko Game Studio**](https://github.com/aivrar/rocko-game-studio) | `v0.3.3` | Co-driven 2D & 3D playable game workbench — JS engine packs (Three.js/PlayCanvas/Phaser/Rapier/Gelatin/Rigby2D), Godot 4, shared Raea MP4 render & portable HTML5 export | [Wiki](https://github.com/aivrar/rocko-game-studio/wiki) · [Releases](https://github.com/aivrar/rocko-game-studio/releases) |
| [**Rocko CAD Studio**](https://github.com/aivrar/rocko-cad-studio) | `v0.3.1` | Code-first parametric mechanical CAD & 3D printing workbench in millimeters — CNC 3D viewport, printability checks, CadQuery/OpenSCAD/FreeCAD installers & binary STL/OBJ export | [Wiki](https://github.com/aivrar/rocko-cad-studio/wiki) · [Releases](https://github.com/aivrar/rocko-cad-studio/releases) |
| [**Rocko Motion Studio**](https://github.com/aivrar/rocko-motion-studio) | `v0.3.3` | Code-first 60 FPS motion graphics, explainers & launch video workbench — shared `raea` & `ashen_core`, `openmontage`, `bloodshot`, beat-synced timeline, Brand Kits & VME handoff | [Wiki](https://github.com/aivrar/rocko-motion-studio/wiki) · [Releases](https://github.com/aivrar/rocko-motion-studio/releases) |
| [**Rocko Code IDE**](https://github.com/aivrar/rocko-code-ide) | `v0.1.2` | VS Code-inspired co-driven codebase workbench — live diffs, SHA-256 locking, local Git, diagnostics, bounded runner & Stage 2 OpenVSCode status | [Wiki](https://github.com/aivrar/rocko-code-ide/wiki) · [Releases](https://github.com/aivrar/rocko-code-ide/releases) |
| [**Rocko LoRA Studio**](https://github.com/aivrar/rocko-lora-studio) | `v0.2.1` | FLUX.2, Wan 2.2, Qwen-Image, LTX-Video, HunyuanVideo, Z-Image Turbo, Flux, Wan 2.1 & SDXL LoRA training studio wrapping `ostris/ai-toolkit` | [Wiki](https://github.com/aivrar/rocko-lora-studio/wiki) · [Releases](https://github.com/aivrar/rocko-lora-studio/releases) |
| [**Rocko Model Arena**](https://github.com/aivrar/rocko-model-arena) | `v0.1.0` | Zero-dependency blind side-by-side AI evaluation lab — shuffled cards, unique-word diff highlights, local Elo leaderboard (base 1500, K=32) & Markdown/JSON scorecards | [Wiki](https://github.com/aivrar/rocko-model-arena/wiki) · [Releases](https://github.com/aivrar/rocko-model-arena/releases) |
| [**Rocko Talking Studio**](https://github.com/aivrar/rocko-talking-studio) | `v0.3.1` | Audio-driven lip-sync & portrait expression studio — 1-click isolated `MuseTalk` & `LivePortrait` runtime installers, TTS integration & VME handoff | [Wiki](https://github.com/aivrar/rocko-talking-studio/wiki) · [Releases](https://github.com/aivrar/rocko-talking-studio/releases) |
| **Rocko Torrent** *(this app)* | `v0.1.6` | BitTorrent & open-weight AI model downloader — PirateFace, NostrFace, AcademicTorrents, Internet Archive, Torznab, magnets, optional seeding, multi-shard bundle verification & static GGUF safety scanning | [Wiki](https://github.com/aivrar/rocko-torrent/wiki) · [Releases](https://github.com/aivrar/rocko-torrent/releases) |
| [**Rocko Train Studio**](https://github.com/aivrar/rocko-train-studio) | `v0.2.3` | Full-spectrum local model & adapter trainer (LLM QLoRA, VLM, `FLUX.2`, `Wan 2.2`, `LTX-Video`, `Kokoro-82M`, `ACE-Step 1.5`, `Whisper`, embeddings & `AnyFlow`) + static GGUF safety checks | [Wiki](https://github.com/aivrar/rocko-train-studio/wiki) · [Releases](https://github.com/aivrar/rocko-train-studio/releases) |

### Official Curated MIT Skill Packs (6 Packs · `v2.0.0` · `74` Deep Skills, `140` Lessons · [`topic:agent-rocko-skill`](https://github.com/topics/agent-rocko-skill))

Install directly inside Agent Rocko via **Work → Role Packs → Discover & Import → Search GitHub (Skill Packs)**:

| Skill Pack | Version | Included Craft | Links |
| --- | --- | --- | --- |
| [**Rocko GameDev Skills**](https://github.com/aivrar/rocko-gamedev-skills) | `v2.0.0` | 24 deep skills, 40 lessons — photoreal Three.js/WebGPU, every visual style, GPU/CPU speed & compression, all engines, combat feel, procedural worlds, adaptive audio & rollback netcode | [Wiki](https://github.com/aivrar/rocko-gamedev-skills/wiki) · [Release](https://github.com/aivrar/rocko-gamedev-skills/releases/latest) |
| [**Rocko 3D Blender Skills**](https://github.com/aivrar/rocko-3d-blender-skills) | `v2.0.0` | 12 deep skills, 24 lessons — metric GLB, UV/PBR cage baking, rigging/blendshapes, watertight LODs, bpy automation, Geometry Nodes, CAD decimation & Blender MCP/Ashen handoff | [Wiki](https://github.com/aivrar/rocko-3d-blender-skills/wiki) · [Release](https://github.com/aivrar/rocko-3d-blender-skills/releases/latest) |
| [**Rocko Motion Video Skills**](https://github.com/aivrar/rocko-motion-video-skills) | `v2.0.0` | 10 deep skills, 20 lessons — damped beat-reactor envelopes, spring/easing choreography, 3D/Ashen shots, VME/FFmpeg bt709 rendering, -14 LUFS audio ducking & shortform cuts | [Wiki](https://github.com/aivrar/rocko-motion-video-skills/wiki) · [Release](https://github.com/aivrar/rocko-motion-video-skills/releases/latest) |
| [**Rocko UI Craft Skills**](https://github.com/aivrar/rocko-ui-craft-skills) | `v2.0.0` | 10 deep skills, 20 lessons — OKLCH/WCAG/APCA color systems, fluid typography, concentric surfaces/shadows/icons, purposeful motion, UX copy/tokens & zero-jank Canvas UI | [Wiki](https://github.com/aivrar/rocko-ui-craft-skills/wiki) · [Release](https://github.com/aivrar/rocko-ui-craft-skills/releases/latest) |
| [**Rocko Gemini Dev Skills**](https://github.com/aivrar/rocko-gemini-dev-skills) | `v2.0.0` | 10 deep skills, 20 lessons — context caching, multimodal verification, structured tool loops, thinking budgets, streaming retries, eval harnesses & Search/Code grounding | [Wiki](https://github.com/aivrar/rocko-gemini-dev-skills/wiki) · [Release](https://github.com/aivrar/rocko-gemini-dev-skills/releases/latest) |
| [**Rocko Game Modding Skills**](https://github.com/aivrar/rocko-game-modding-skills) | `v2.0.0` | 8 deep skills, 16 lessons — sandbox isolation, Unreal/Unity/Godot/Bethesda loaders, DDS/BC7 normals, skeleton retargeting, audio banks, digest rollback & VME showcases | [Wiki](https://github.com/aivrar/rocko-game-modding-skills/wiki) · [Release](https://github.com/aivrar/rocko-game-modding-skills/releases/latest) |

> **Explore more:** [agentrocko.com](https://agentrocko.com/) · [User Manual](https://agentrocko.com/manual/) · [All Projects](https://agentrocko.com/projects/) · [Rocko Apps Guide](https://github.com/aivrar/AgentRocko/wiki/Rocko-Apps) · [Role & Skill Packs Guide](https://github.com/aivrar/AgentRocko/wiki/Role-and-Skill-Packs)

## License

MIT — see [LICENSE](LICENSE).
