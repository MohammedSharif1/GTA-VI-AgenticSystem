"""Audio engineer node: shared upstream stage for audio strategy resolution."""

from pathlib import Path
from src.agents.state import AgentState, set_current_node, update_state_timestamp
from src.audio import resolve_audio_for_job, DemucsSeparator, STRATEGY_KEEP_ORIGINAL
from src.tts import EdgeTTSProvider
from src.db import SqliteCandidateRepository


def audio_engineer_node(state: AgentState) -> AgentState:
    """
    Shared upstream stage for audio resolution:
    - Attempt stem separation (Demucs) if music + speech overlap
    - Fallback to edge-tts English VO + FFmpeg ducking
    - Returns audio_strategy, audio_path, expect_audio_stream
    """
    job = state["job"]
    candidate_id = state["candidate_id"]
    editor_result = state.get("editor_result", {})
    repo = SqliteCandidateRepository()

    cut_path = editor_result.get("cut_path")
    if not cut_path:
        raise ValueError("No cut_path from editor_node")

    work_dir = Path(cut_path).parent

    # Resolve audio strategy using existing pipeline logic
    audio_outcome = resolve_audio_for_job(
        job=job,
        cut_video_path=Path(cut_path),
        work_dir=work_dir,
        separator=DemucsSeparator(),
        tts_provider=EdgeTTSProvider(),
    )

    state = dict(state)
    state["audio_result"] = {
        "strategy": audio_outcome.strategy,
        "audio_path": str(audio_outcome.audio_path) if audio_outcome.audio_path else None,
        "expect_audio_stream": audio_outcome.expect_audio_stream,
        "source_muted": audio_outcome.source_muted,
        "warnings": audio_outcome.warnings,
    }
    state["audio_strategy"] = audio_outcome.strategy
    state["job"] = job

    # If audio needs muxing, we'll do it in localization_node via pipeline helpers
    # For now, store the audio outcome for downstream use

    state = set_current_node(state, "localization_node")
    return update_state_timestamp(state)