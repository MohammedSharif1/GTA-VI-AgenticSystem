# The Find Feed — Architecture & Scope Baseline

This document reflects the 10 locked architectural decisions across schema, config, gates, and pipeline interfaces.

## Confirmed Architecture Decisions

| Area | Locked Decision |
|---|---|
| Operator & Runtime | Solo operator on local machine; zero-cost ($0) / free-tier or local open-source interfaces |
| Source Types (`source_type`) | `operator_original`, `official_rockstar`, `creator_clip` |
| Permission Gate | Non-blocking for editing/rendering/QA (`human_approved` required only before public posting; optional `permission_proof_uri` warns if absent) |
| Discovery & Ingestion | `scout_agent` (YouTube Data API v3 / RSS + Twitch Helix) + pluggable `source_resolver` recording method, original duration, and `source_sha256` |
| Dual-Variant Output | Every job outputs `<job_id>_en.mp4` and `<job_id>_ar.mp4` (`libass` + `Noto Sans Arabic` + `config/glossary_ar.yaml`), flipping on `language_spoken == "ar"` |
| Audio & Free TTS | Local stem separation (`demucs`/`htdemucs` interface) when speech + licensed music overlap; fallback to `edge-tts` (`en-US-AndrewNeural`) + FFmpeg ducking |
| Universal Geometry | Strictest union safe zone (`top: 15%`, `bottom: 22%`, `right: 15%`, `1080x1920`, `<= 60s` final, `<= 40s` excerpt) |
| Series & Hook Banner | All 5 categories aligned in `config/series_templates.yaml` + mandatory `hook_agent` (1–3s EN/AR banner) |
| Canonical State & Paths | SQLite (`data/find_feed.db`) lifecycle ledger + paths relative to `FIND_FEED_ROOT` / `MEDIA_ROOT` |
| Dedup, Patch & Evidence | Canonical `source_url`, `topic_key`, `game_version` / `patch_tag`, structured `evidence[]` list |
| Commercial Posture | `commercial_use: false` hard-locked until explicit legal clearance |
| Takedown & Take-Two | `REMOVAL_CONTACT_EMAIL` injected dynamically; `take2_outreach_required: false` (`parked_operating_under_published_policy`) |
