# Multi-Agent Orchestration Package Implementation Plan

## Overview
Build a stateful, typed multi-agent workflow in `src/agents/` that wires 6 specialized agents as nodes calling existing deterministic tools. The workflow uses a clean typed state-graph runner with SQLite checkpointing.

---

## Phase 0: Verify Repository Structure ✅

All required files confirmed present:
- `src/db.py` - SQLite state store with CandidateRepository
- `src/audio.py` - Vocal separation, TTS fallback, ducking
- `src/tts.py` - EdgeTTSProvider (free, zero API key)
- `src/scout_agent.py` - YouTube/Twitch discovery + scoring
- `src/hook_agent.py` - Bilingual hook banner generator
- `src/ingestion.py` - Pluggable source file ingestion
- `src/pipeline.py` - Dual-variant render orchestration (EN/AR)
- Supporting modules: `cut.py`, `reframe.py`, `credit.py`, `subtitles.py`, `arabic.py`, `qa.py`, `gates.py`, `dedup.py`, `policy.py`, `paths.py`

---

## Phase 1: Install Free Local Dependencies

### 1.1 Install `edge-tts` and `faster-whisper` in `.venv`
```bash
.\.venv\Scripts\python.exe -m pip install edge-tts>=6.1.0 faster-whisper>=1.0.0
```
- **Keep $0 budget**: Skip PyTorch/Demucs unless lightweight wheel available
- Keep `DemucsSeparator` interface + FFmpeg ducking fallback intact

### 1.2 Verify TTS Works
```bash
.\.venv\Scripts\python.exe -c "from src.tts import EdgeTTSProvider; EdgeTTSProvider().synthesize('Test', 'test.mp3')"
```

---

## Phase 2: Build Multi-Agent Orchestration Package (`src/agents/`)

### 2.1 Create Package Structure
```
src/agents/
├── __init__.py
├── graph.py          # Typed state-graph runner with SQLite checkpointing
├── state.py          # TypedAgentState, AgentState, transitions
├── nodes/
│   ├── __init__.py
│   ├── scout_agent_node.py
│   ├── gate_check_node.py
│   ├── ingestion_check_node.py
│   ├── hook_script_node.py
│   ├── editor_node.py
│   ├── audio_engineer_node.py
│   ├── localization_node.py
│   └── qa_gate_node.py
└── utils.py          # Shared helpers
```

### 2.2 State Graph Design (`src/agents/state.py`)

```python
from typing import TypedDict, Literal, Optional
from dataclasses import dataclass, field
from datetime import datetime

class AgentState(TypedDict):
    # Input
    candidate_id: str
    job: dict  # Full job dict from DB
    
    # Runtime state
    current_node: str
    retry_count: int
    max_retries: int  # 2 for QA failures
    last_error: Optional[str]
    
    # Gate / ingestion status
    gates_passed: bool
    source_resolved: bool
    
    # Artifacts produced at each stage
    scout_result: Optional[dict]
    hook_result: Optional[dict]
    editor_result: Optional[dict]        # cut_path, reframed_path, credited_path (shared)
    audio_result: Optional[dict]         # audio_strategy, audio_path, expect_audio_stream
    localization_result: Optional[dict]  # en_segments, ar_segments, hook_en_burned, hook_ar_burned
    qa_result: Optional[dict]
    
    # Final outputs
    output_en_path: Optional[str]
    output_ar_path: Optional[str]
    audio_strategy: Optional[str]
    
    # Checkpoint metadata
    updated_at: str
    checkpoint_id: Optional[str]
```

### 2.3 Graph Runner (`src/agents/graph.py`)

- **Lightweight typed state-graph** (no external langgraph dependency)
- **SQLite checkpointing** via `src/db.py` - persist state after each node
- **Node execution**: Each node is a pure function `AgentState -> AgentState`
- **Conditional edges**: QA failure routes back to editor/localization (max 2 retries)
- **Human checkpoint**: After QA passes, transition to `qa_passed` with `publish_clearance=False`
- **Early exits**: `gate_check_node` → `blocked`; `ingestion_check_node` → `awaiting_source`

```python
# Node signatures (execution order)
def scout_agent_node(state: AgentState) -> AgentState: ...
def gate_check_node(state: AgentState) -> AgentState: ...
def ingestion_check_node(state: AgentState) -> AgentState: ...
def hook_script_node(state: AgentState) -> AgentState: ...
def editor_node(state: AgentState) -> AgentState: ...
def audio_engineer_node(state: AgentState) -> AgentState: ...
def localization_node(state: AgentState) -> AgentState: ...
def qa_gate_node(state: AgentState) -> AgentState: ...

# Routing logic
def route_after_scout(state: AgentState) -> Literal["gate_check_node", "blocked"]:
    return "gate_check_node"  # always proceed to gate check

def route_after_gates(state: AgentState) -> Literal["ingestion_check_node", "blocked"]:
    return "ingestion_check_node" if state["gates_passed"] else "blocked"

def route_after_ingestion(state: AgentState) -> Literal["hook_script_node", "awaiting_source"]:
    return "hook_script_node" if state["source_resolved"] else "awaiting_source"

def route_after_qa(state: AgentState) -> Literal["editor_node", "localization_node", "complete"]:
    if state["qa_result"]["passed"]:
        return "complete"
    if state["retry_count"] >= state["max_retries"]:
        return "complete"  # Will transition to qa_failed
    # Decide which node to retry based on QA failure type
    if any("safe_zone" in f or "duration" in f for f in state["qa_result"]["failures"]):
        return "editor_node"
    return "localization_node"
```

### 2.4 Node Implementations

| Node | Source Files | Key Responsibilities |
|------|--------------|---------------------|
| `scout_agent_node` | `scout_agent.py`, `dedup.py`, `db.py` | Discover YT/Twitch candidates, dedupe by canonical_url/topic_key/7-day window, insert SQLite (status: `triaged`) |
| `gate_check_node` | `gates.py` | **Call `validate_job_gates(job)` immediately after scout.** If hard gate fails (blocked topic, Red sensitivity, opt-out creator, >40s excerpt) → halt, set SQLite status=`blocked`. |
| `ingestion_check_node` | `ingestion.py` | **Before any media processing**, resolve `source_file` via `IngestionRegistry`. If missing → checkpoint, pause at status=`awaiting_source`. |
| `hook_script_node` | `hook_agent.py`, `series_templates.yaml` | Generate 1-3s EN/AR hook banners + narration for all 5 categories. Returns `hook_text_en`, `hook_text_ar`, timing. |
| `editor_node` | `cut.py`, `reframe.py`, `credit.py` | **Shared upstream stage**: Trim ≤40s, reframe 1080x1920 (15% top, 22% bottom, 15% right), burn source attribution by `source_type`. Outputs `cut_path`, `reframed_path`, `credited_path` (single shared vertical master). |
| `audio_engineer_node` | `audio.py`, `tts.py` | **Shared upstream stage**: Stem separation attempt → edge-tts English VO + FFmpeg ducking fallback. Returns `audio_strategy`, `audio_path`, `expect_audio_stream`. |
| `localization_node` | `subtitles.py`, `arabic.py`, `hook_agent.py:burn_hook_banner` | **Bilingual rendering stage**: Transcribe, translate to MSA (glossary_ar.yaml), handle AR source flip. **Burn language-specific hook banner** (`hook_text_en` on `_en.mp4`, `hook_text_ar` on `_ar.mp4`) + EN/AR subtitles. Calls `pipeline.py` helpers for dual-variant assembly. |
| `qa_gate_node` | `qa.py`, `gates.py` | Run `run_dual_variant_qa()`, retry logic (2x), route back to `editor_node` or `localization_node`. On pass: transition SQLite to `qa_passed` with `publish_clearance=False` (human checkpoint). |

**Key Principle**: Never duplicate business logic - call existing functions directly. **FFmpeg execution stays in `pipeline.py` / module functions**; nodes prepare inputs/artifacts only.

---

## Phase 3: CLI Integration (`src/run.py`)

Add new subcommand:
```bash
python -m src.run agent --candidate <candidate_id>  # Run full 6-agent graph
python -m src.run agent --demo                       # Run with demo candidate
```

### CLI Implementation
- Load candidate from SQLite by ID
- Initialize `AgentState` from candidate record
- Execute graph runner
- Print final state / outputs

---

## Phase 4: Tests (`tests/test_agents.py`)

### Unit Tests
- Test each node in isolation with mocked dependencies
- Verify state transitions are correct

### Integration Tests
- **Full graph execution**: `--candidate` end-to-end
- **QA retry loop**: Simulate QA failure → route back → pass on retry
- **Human approval pause**: Verify `publish_clearance=False` after QA pass, status=`qa_passed`

### Test Fixtures
- Use existing `sandbox` fixture (isolated temp dir with configs)
- Create demo candidate in SQLite for `--demo` mode

---

## Phase 5: Run Full Test Suite

```bash
.\.venv\Scripts\python.exe -m pytest tests/ -v
```
- Verify all existing tests pass
- Verify new `test_agents.py` tests pass

---

## Four Critical Refinements (from user feedback)

These adjustments are baked into the node design above:

### 1. Enforce `validate_job_gates()` Upfront (after Scout)
- **Node**: `gate_check_node` runs immediately after `scout_agent_node`
- **Action**: Calls `src/gates.py:validate_job_gates(job)` with `require_hooks=False` (hooks generated later)
- **Hard failures** (blocked topic, Red sensitivity, opt-out creator, >40s excerpt) → halt immediately, set SQLite status=`blocked`, persist audit log
- **Soft warnings** (pending permission, missing hooks) → log warnings, continue to `ingestion_check_node`

### 2. Handle Missing `source_file` Gracefully (before Media Processing)
- **Node**: `ingestion_check_node` runs after gates pass, before any FFmpeg work
- **Action**: Calls `IngestionRegistry().ingest(job)` from `src/ingestion.py`
- **If unresolved**: Checkpoint state, set SQLite status=`awaiting_source`, pause graph (no crash)
- **If resolved**: Apply receipt to job (sha256, duration, acquisition_method), proceed to `hook_script_node`

### 3. Fix Stage Ordering & Language-Specific Overlays
- **Upstream (shared)**: `editor_node` (cut + reframe + credit) + `audio_engineer_node` (audio strategy) produce **single shared vertical master** (`credited_path` + resolved audio)
- **Downstream (bilingual)**: `localization_node` handles **language-specific rendering**:
  - Burns `hook_text_en` on `_en.mp4` + `hook_text_ar` on `_ar.mp4` (via `hook_agent.py:burn_hook_banner`)
  - Generates EN/AR subtitle segments (via `subtitles.py` + `arabic.py`)
  - Assembles final `_en.mp4` + `_ar.mp4` via `pipeline.py` helpers
- **Why**: Avoids burning a single hook banner before language split; ensures each variant gets correct RTL/LTR overlay

### 4. Delegate FFmpeg Execution to `pipeline.py` Helpers
- **Nodes prepare artifacts only**: hooks, audio strategy, subtitle files, segment timings
- **Nodes call `pipeline.py` functions** for actual FFmpeg operations:
  - `pipeline.py:render_job()` stages (or extracted helpers) handle cut/reframe/credit/mux/burn
  - `src/audio.py:mix_voiceover_with_ducking()`, `mux_audio_track()`
  - `src/subtitles.py:burn_ass_subtitles()`
  - `src/hook_agent.py:burn_hook_banner()`
- **Result**: All FFmpeg commands + `logs/runs.jsonl` telemetry stay in one place (`pipeline.py`), nodes remain pure logic

---

## Architecture Decisions & Trade-offs

| Decision | Rationale |
|----------|-----------|
| Custom state-graph (no langgraph) | Lightweight, zero extra deps, full control over SQLite checkpointing |
| SQLite checkpoints after each node | Durability, resumability, audit trail in existing DB |
| Max 2 retries for QA | Prevents infinite loops, matches requirement |
| Route QA failures to editor vs localization | Safe-zone/duration issues → editor; subtitle/translation issues → localization |
| Human checkpoint at `qa_passed` | Enforces non-blocking permission model (Decision 1) |

---

## Open Questions (Resolved)

1. **What if Demucs isn't available?** → Audio node already handles this via FFmpeg ducking fallback (existing code)
2. **How to handle Arabic source flip?** → Already implemented in `pipeline.py:_extract_bilingual_segments()` - reuse
3. **Where does graph state persist?** → SQLite via `db.py` - add `agent_checkpoints` table or reuse `candidates` with JSON blob
4. **CLI demo mode** → Create a synthetic candidate in-memory, run full graph without external API calls

---

## Implementation Order

1. **Install deps** → Verify TTS works
2. **Create `src/agents/` package** with `state.py`, `graph.py`
3. **Implement 8 nodes** in `src/agents/nodes/` (scout, gate_check, ingestion_check, hook_script, editor, audio_engineer, localization, qa_gate)
4. **Add CLI command** to `src/run.py` (`agent` subcommand)
5. **Write tests** in `tests/test_agents.py`
6. **Run full pytest suite**

---

## Validation Criteria

- [ ] `edge-tts` and `faster-whisper` import successfully in `.venv`
- [ ] `python -m src.run agent --demo` completes without external API keys
- [ ] All 8 nodes execute in sequence (scout → gate_check → ingestion_check → hook_script → editor → audio_engineer → localization → qa_gate)
- [ ] **Gate check**: Hard failure (Red sensitivity, opt-out, >40s) → status=`blocked`, no media processing
- [ ] **Ingestion check**: Missing `source_file` → status=`awaiting_source`, graph pauses (no crash)
- [ ] **Stage ordering**: Single shared vertical master produced before bilingual split; language-specific hook banners burned on each variant
- [ ] **FFmpeg delegation**: All encoding commands route through `pipeline.py` helpers; `logs/runs.jsonl` telemetry captured
- [ ] QA failure triggers retry (max 2) with correct routing (editor vs localization)
- [ ] On QA pass: candidate status = `qa_passed`, `publish_clearance=False`
- [ ] Both `<job_id>_en.mp4` and `<job_id>_ar.mp4` produced with correct hooks + subtitles
- [ ] Full `pytest tests/` passes (including new tests)