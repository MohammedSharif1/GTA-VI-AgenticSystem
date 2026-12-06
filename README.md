# The Find Feed — GTA VI Clips System

A one-person, zero-cost ($0 local/free-tier) vertical video operation turning verified GTA VI moments into **dual bilingual 9:16 renders** (`<job_id>_en.mp4` and `<job_id>_ar.mp4`) sized for a universal single-master safe zone across YouTube Shorts, TikTok, Instagram Reels, and Snapchat Spotlight.

See [PHASE_1_SCOPE.md](PHASE_1_SCOPE.md) for the locked architecture decisions and boundaries.

## Architecture Highlights

- **Source Polymorphism (`source_type`)**: Supports `operator_original` (bypasses creator checks/overlays), `official_rockstar` (Rockstar attribution), and `creator_clip` (non-blocking permission warning during edit/render/QA; requires `human_approved: true` only before public posting).
- **Scouting & Pluggable Ingestion**: `src/scout_agent.py` (YouTube RSS / Data API v3 + Twitch Helix API) and `src/ingestion.py` (`data/raw/` local drop or `source_resolver` recording method, original duration, and `source_sha256`).
- **Audio Separation & Free TTS**: Local `demucs` (`htdemucs`) stem separation when speech overlaps licensed music, with automatic fallback to muting contaminated audio + free `edge-tts` English narration (`en-US-AndrewNeural`) + FFmpeg ambient ducking (`src/audio.py`, `src/tts.py`).
- **Universal Safe Zone**: Single master geometry (`1080x1920`, `<= 60s` final, `<= 40s` excerpt, `top >= 15%`, `bottom >= 22%`, `right >= 15%`) enforced by `src/policy.py` and `src/qa.py`.
- **Dual EN/AR Output & Hook Banner**: `src/hook_agent.py` generates bilingual opening banners (`1-3s`); `src/pipeline.py` outputs `<job_id>_en.mp4` and `<job_id>_ar.mp4` (`libass` + `Noto Sans Arabic` + `config/glossary_ar.yaml`), flipping cleanly when `language_spoken == "ar"`.
- **SQLite Canonical Store & Portability**: `data/find_feed.db` (`src/db.py`) tracks the full candidate lifecycle with relative asset paths anchored to `FIND_FEED_ROOT` / `MEDIA_ROOT`.
- **Non-Commercial & Takedown Config**: `commercial_use: false` locked; `take2_outreach_required: false`; `REMOVAL_CONTACT_EMAIL` injected dynamically into captions.

## Quick Start

```bash
# 1. Check environment, FFmpeg, universal safe zone, and governance
python -m src.run check

# 2. Triage a candidate (logs to SQLite + JSON + runs.jsonl)
python src/find_feed.py --example
python src/find_feed.py --interactive

# 3. Render dual _en.mp4 and _ar.mp4 outputs from a job YAML
python -m src.run job jobs/example_job.yaml --dry-run
python -m src.run job jobs/example_job.yaml

# 4. Lifecycle management
python -m src.run approve <CANDIDATE_ID> --proof data/proofs/dm.png
python -m src.run flag-patch patch-1.02
python -m src.run export-sheet out/sheet_export.csv
```

## Running Tests

```bash
python -m pytest tests/
```
