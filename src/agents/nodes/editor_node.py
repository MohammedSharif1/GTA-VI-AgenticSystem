"""Editor node: shared upstream stage for cut, reframe, and credit overlay."""

from pathlib import Path
from src.agents.state import AgentState, set_current_node, update_state_timestamp
from src.cut import cut_excerpt
from src.reframe import reframe_9_16
from src.credit import burn_credit_overlay, generate_credit_text
from src.policy import load_policy, universal_safe_zone
from src.paths import out_dir
from src.db import SqliteCandidateRepository


def editor_node(state: AgentState) -> AgentState:
    """
    Shared upstream stage:
    - Trim <=40s excerpt (cut.py)
    - Reframe to 1080x1920 using universal safe zone (reframe.py)
    - Burn source attribution based on source_type (credit.py)
    Outputs: cut_path, reframed_path, credited_path (single shared vertical master)
    """
    job = state["job"]
    candidate_id = state["candidate_id"]
    repo = SqliteCandidateRepository()

    work_dir = out_dir() / candidate_id
    work_dir.mkdir(parents=True, exist_ok=True)

    # Get source file path from ingestion receipt
    source_file_rel = job.get("source_file")
    if not source_file_rel:
        raise ValueError("No source_file in job after ingestion check")

    from src.paths import resolve_media_path
    source_path = resolve_media_path(source_file_rel)
    if not source_path or not source_path.is_file():
        raise FileNotFoundError(f"Resolved source file not found: {source_path}")

    policy = load_policy()
    master = universal_safe_zone(policy)

    # Determine if we should mute audio at cut stage
    from src.gates import is_music_audible
    has_music = is_music_audible(job)
    has_speech = bool(job.get("has_creator_speech", True))
    use_vo = bool(job.get("use_ai_voiceover", False))
    cut_mute = has_music and not has_speech and not use_vo

    # Stage 1: Cut excerpt
    cut_path = work_dir / "cut.mp4"
    cut_info = cut_excerpt(
        str(source_path),
        str(cut_path),
        float(job["start_time"]),
        float(job["end_time"]),
        mute_audio=cut_mute,
    )

    # Stage 2: Reframe to 9:16 vertical
    reframed_path = work_dir / "vertical.mp4"
    reframe_9_16(
        str(cut_path),
        str(reframed_path),
        x_offset_ratio=float(job.get("x_offset_ratio", 0.5) or 0.5),
        width=master.width,
        height=master.height,
    )

    # Stage 3: Burn credit overlay (source attribution)
    credit_text = generate_credit_text(
        str(job.get("creator_name") or ""),
        job.get("creator_channel_url"),
        source_type=str(job.get("source_type") or "creator_clip"),
    )
    credited_path = work_dir / "credited.mp4"
    burn_credit_overlay(
        str(reframed_path),
        str(credited_path),
        credit_text,
        top_margin_pct=master.top_safe_pct,
        video_height=master.height,
    )

    state = dict(state)
    state["editor_result"] = {
        "cut_path": str(cut_path),
        "reframed_path": str(reframed_path),
        "credited_path": str(credited_path),
        "cut_duration": cut_info.duration_seconds,
        "width": master.width,
        "height": master.height,
        "top_safe_pct": master.top_safe_pct,
        "bottom_safe_pct": master.bottom_safe_pct,
        "right_safe_pct": master.right_safe_pct,
    }
    state["job"] = job

    state = set_current_node(state, "audio_engineer_node")
    return update_state_timestamp(state)