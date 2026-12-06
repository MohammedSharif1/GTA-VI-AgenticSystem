"""Localization node: bilingual rendering with language-specific hooks and subtitles."""

from pathlib import Path
from src.agents.state import AgentState, set_current_node, update_state_timestamp
from src.hook_agent import burn_hook_banner
from src.subtitles import (
    LocalWhisperTranscriber,
    generate_english_ass_subtitles,
    burn_ass_subtitles,
    fallback_segments_from_job,
)
from src.arabic import translate_to_arabic, load_glossary, translate_to_english, generate_arabic_ass_subtitles
from src.audio import (
    STRATEGY_KEEP_ORIGINAL,
    STRATEGY_SEPARATED_VOCALS,
    mux_audio_track,
)
from src.pipeline import _extract_bilingual_segments, _strip_audio
from src.policy import load_policy, universal_safe_zone
from src.ffmpeg_tools import probe_media
from src.db import SqliteCandidateRepository


def localization_node(state: AgentState) -> AgentState:
    """
    Bilingual rendering stage:
    - Transcribe speech, translate to MSA Arabic (glossary_ar.yaml)
    - Handle Arabic source flip (language_spoken == "ar")
    - Burn language-specific hook banner (hook_text_en on _en.mp4, hook_text_ar on _ar.mp4)
    - Burn EN/AR subtitles
    - Assemble final <job_id>_en.mp4 and <job_id>_ar.mp4
    Calls pipeline.py helpers for dual-variant assembly.
    """
    job = state["job"]
    candidate_id = state["candidate_id"]
    editor_result = state.get("editor_result", {})
    audio_result = state.get("audio_result", {})
    hook_result = state.get("hook_result", {})
    repo = SqliteCandidateRepository()

    credited_path = editor_result.get("credited_path")
    if not credited_path:
        raise ValueError("No credited_path from editor_node")

    audio_strategy = audio_result.get("strategy", STRATEGY_KEEP_ORIGINAL)
    audio_path = audio_result.get("audio_path")
    expect_audio = audio_result.get("expect_audio_stream", True)

    work_dir = Path(credited_path).parent
    policy = load_policy()
    master = universal_safe_zone(policy)
    cut_duration = editor_result.get("cut_duration", 30.0)

    # Apply audio to credited video to create audio_ready_path
    audio_ready_path = work_dir / "vertical_audio.mp4"
    if audio_path:
        mux_audio_track(Path(credited_path), Path(audio_path), audio_ready_path)
    elif not expect_audio:
        _strip_audio(Path(credited_path), audio_ready_path)
    else:
        audio_ready_path = Path(credited_path)

    # Extract bilingual segments (handles Arabic source flip)
    en_segments, ar_segments = _extract_bilingual_segments(
        job=job,
        media_for_stt=audio_ready_path,
        duration_seconds=cut_duration,
        audio_strategy=audio_strategy,
        transcriber=LocalWhisperTranscriber(),
    )

    # Get hook texts from hook_result
    hook_en = hook_result.get("hook_text_en", "")
    hook_ar = hook_result.get("hook_text_ar", "")
    hook_start = hook_result.get("start_seconds", 0.0)
    hook_end = hook_result.get("end_seconds", 3.0)
    hook_end = min(hook_end, cut_duration)

    # Render English variant
    hook_en_path = work_dir / "hook_en.mp4"
    burn_hook_banner(
        str(audio_ready_path),
        str(hook_en_path),
        hook_en,
        start_seconds=hook_start,
        end_seconds=hook_end,
        top_margin_pct=master.top_safe_pct,
        video_height=master.height,
        prefer_arabic=False,
    )

    final_en = work_dir / f"{candidate_id}_en.mp4"
    if en_segments:
        ass_en = generate_english_ass_subtitles(
            en_segments,
            work_dir / f"{candidate_id}_en.ass",
            width=master.width,
            height=master.height,
            bottom_margin_pct=master.bottom_safe_pct,
            right_margin_pct=master.right_safe_pct,
        )
        burn_ass_subtitles(hook_en_path, ass_en, final_en)
    else:
        hook_en_path.replace(final_en)

    # Render Arabic variant
    hook_ar_path = work_dir / "hook_ar.mp4"
    burn_hook_banner(
        str(audio_ready_path),
        str(hook_ar_path),
        hook_ar,
        start_seconds=hook_start,
        end_seconds=hook_end,
        top_margin_pct=master.top_safe_pct,
        video_height=master.height,
        prefer_arabic=True,
    )

    final_ar = work_dir / f"{candidate_id}_ar.mp4"
    if ar_segments:
        ass_ar = generate_arabic_ass_subtitles(
            ar_segments,
            work_dir / f"{candidate_id}_ar.ass",
            width=master.width,
            height=master.height,
            bottom_margin_pct=master.bottom_safe_pct,
            right_margin_pct=master.right_safe_pct,
        )
        burn_ass_subtitles(hook_ar_path, ass_ar, final_ar)
    else:
        hook_ar_path.replace(final_ar)

    # Verify outputs exist
    if not final_en.is_file():
        raise RuntimeError(f"English variant not produced: {final_en}")
    if not final_ar.is_file():
        raise RuntimeError(f"Arabic variant not produced: {final_ar}")

    state = dict(state)
    state["localization_result"] = {
        "en_segments": en_segments,
        "ar_segments": ar_segments,
        "output_en_path": str(final_en),
        "output_ar_path": str(final_ar),
        "audio_ready_path": str(audio_ready_path),
    }
    state["output_en_path"] = str(final_en)
    state["output_ar_path"] = str(final_ar)
    state["job"] = job

    state = set_current_node(state, "qa_gate_node")
    return update_state_timestamp(state)