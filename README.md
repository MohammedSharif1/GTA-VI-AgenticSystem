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

## 8-Agent Orchestration System

The `src/agents/` package provides a stateful, typed multi-agent workflow that wires 6 specialized agents as nodes calling existing deterministic tools — never duplicating business logic. Uses a lightweight typed state-graph runner with SQLite checkpointing.

### Agent Nodes (execution order)

| # | Node | Source Files | Key Responsibilities |
|---|------|-------------|---------------------|
| 1 | `scout_agent_node` | `scout_agent.py`, `dedup.py`, `db.py` | Discover YT/Twitch GTA VI candidates, dedupe by canonical URL/topic_key/7-day window, insert SQLite (`triaged`) |
| 2 | `gate_check_node` | `gates.py` | Call `validate_job_gates()`; hard failures → `blocked` (halts immediately) |
| 3 | `ingestion_check_node` | `ingestion.py` | Resolve `source_file` via `IngestionRegistry`; missing → `awaiting_source` (pauses) |
| 4 | `hook_script_node` | `hook_agent.py`, `series_templates.yaml` | Generate 1-3s EN & AR opening hook banners + narration for all 5 categories |
| 5 | `editor_node` | `cut.py`, `reframe.py`, `credit.py` | Shared: trim ≤40s, reframe 1080×1920 (15% top, 22% bottom, 15% right), burn attribution by `source_type` |
| 6 | `audio_engineer_node` | `audio.py`, `tts.py` | Shared: stem separation → edge-tts English VO + FFmpeg ducking fallback |
| 7 | `localization_node` | `subtitles.py`, `arabic.py`, `hook_agent.py` | Bilingual: transcribe → translate to MSA (glossary_ar.yaml), handle AR source flip, burn language-specific hook banners + subtitles → `_en.mp4` + `_ar.mp4` |
| 8 | `qa_gate_node` | `qa.py`, `gates.py` | Run `run_dual_variant_qa()`; retry (max 2) → routes to editor/localization; pass → `qa_passed` with `publish_clearance=False` (human checkpoint) |

### CLI Commands

```bash
# Run full agent graph on existing candidate
python -m src.run agent --candidate <candidate_id>

# Run with synthetic demo (auto-generates demo.mp4 if missing)
python -m src.run agent --demo

# Live discovery from YouTube/Twitch
python -m src.run agent --discover
python -m src.run agent --discover --youtube-channel UC_CHANNEL_ID --limit 20

# Resume from checkpointed state
python -m src.run agent --resume <candidate_id>

# Interactive review & approval
python -m src.run approve <candidate_id> --proof data/proofs/dm.png
```

### QA Retry Loop

When QA fails on safe zones/duration → routes back to `editor_node` → `audio_engineer_node` → `localization_node` → `qa_gate_node`.
When QA fails on subtitles/audio/hooks → routes back to `localization_node` → `qa_gate_node`.
Max 2 retries; exhausted → `qa_failed` status.

### Checkpointing & Resumability

State is checkpointed to SQLite `flags_json` after each node. Use `--resume <candidate_id>` to restart from the last checkpointed node (e.g., resuming automatically once a missing `source_file` is placed in `data/raw/`).

### Running Tests

```bash
# Full test suite (99 tests)
python -m pytest tests/ -v

# Agent-specific tests
python -m pytest tests/test_agents.py -v
```
