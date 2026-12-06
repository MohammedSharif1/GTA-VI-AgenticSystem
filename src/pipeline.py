"""Render orchestration: gates -> ingestion -> hook -> cut -> reframe -> audio -> credit -> dual EN/AR subtitles -> QA.

Enforces Decisions 1–10:
- Non-blocking creator permission during editing/rendering/QA.
- Pluggable ``IngestionRegistry`` recording method, original duration, and SHA-256.
- Dedicated ``hook_agent`` generating opening EN/AR banners (1-3s).
- Audio tree: stem separation attempt on speech+music overlap, free ``edge-tts``
  English voiceover + FFmpeg ducking fallback, or mute (R10).
- Universal single-master safe-zone geometry (1080x1920, top 15%, bottom 22%, right 15%, <=60s).
- Two burned-in final variants per job: ``<job_id>_en.mp4`` and ``<job_id>_ar.mp4``
  with Arabic source flipping when ``language_spoken == "ar"``.
- All persisted file paths relative to ``FIND_FEED_ROOT`` / ``MEDIA_ROOT``.
- ``publish_clearance`` always ``False`` from rendering.
"""

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.arabic import (
    generate_arabic_ass_subtitles,
    load_glossary,
    translate_to_arabic,
    translate_to_english,
)
from src.audio import (
    STRATEGY_KEEP_ORIGINAL,
    STRATEGY_MUTED_SILENT,
    STRATEGY_SEPARATED_VOCALS,
    VocalSeparator,
    mux_audio_track,
    resolve_audio_for_job,
)
from src.credit import (
    burn_credit_overlay,
    format_caption_credit,
    generate_credit_text,
)
from src.cut import cut_excerpt
from src.db import SqliteCandidateRepository
from src.ffmpeg_tools import MediaToolError, run_ffmpeg, tool_versions
from src.gates import (
    GateValidationError,
    is_music_audible,
    validate_hook_gates,
    validate_job_gates,
)
from src.hook_agent import HookGenerator, burn_hook_banner, run_hook_agent
from src.ingestion import IngestionRegistry
from src.paths import out_dir, runs_log_path, to_relative_path
from src.policy import load_policy, universal_safe_zone
from src.qa import QaReport, run_dual_variant_qa
from src.reframe import reframe_9_16
from src.subtitles import (
    LocalWhisperTranscriber,
    Transcriber,
    burn_ass_subtitles,
    fallback_segments_from_job,
    generate_english_ass_subtitles,
)
from src.tts import TTSProvider

STATUS_SUCCESS = "SUCCESS"
STATUS_QA_FAILED = "QA_FAILED"
STATUS_BLOCKED = "BLOCKED"
STATUS_AWAITING_SOURCE = "AWAITING_SOURCE_FILE"
STATUS_FAILED = "FAILED"
STATUS_PLANNED = "PLANNED"


@dataclass(frozen=True)
class StageResult:
    """Outcome of a single pipeline stage."""

    name: str
    status: str
    detail: str = ""
    output: str | None = None


@dataclass
class RenderResult:
    """Everything the operator needs to know about one dual-variant render attempt."""

    job_id: str
    status: str
    audio_muted: bool = False
    audio_strategy: str = STRATEGY_KEEP_ORIGINAL
    output_path: str | None = None  # Legacy alias pointing to EN variant
    output_en_path: str | None = None
    output_ar_path: str | None = None
    captions: dict[str, str] = field(default_factory=dict)
    stages: list[StageResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    qa: QaReport | None = None
    qa_en: QaReport | None = None
    qa_ar: QaReport | None = None
    error: str | None = None
    execution_seconds: float = 0.0

    def to_log(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "job_id": self.job_id,
            "status": self.status,
            "publish_clearance": False,
            "audio_muted": self.audio_muted,
            "audio_strategy": self.audio_strategy,
            "execution_seconds": round(self.execution_seconds, 2),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "stages": [
                {"name": s.name, "status": s.status, "detail": s.detail}
                for s in self.stages
            ],
            "warnings": self.warnings,
        }
        if self.output_en_path:
            payload["output_en"] = to_relative_path(self.output_en_path)
            payload["output_file"] = to_relative_path(self.output_en_path)
        if self.output_ar_path:
            payload["output_ar"] = to_relative_path(self.output_ar_path)
        if self.error:
            payload["error"] = self.error
        if self.qa_en:
            payload["qa_en"] = {
                "passed": self.qa_en.passed,
                "failures": [
                    {"check": c.name, "detail": c.detail}
                    for c in self.qa_en.failures
                ],
            }
        if self.qa_ar:
            payload["qa_ar"] = {
                "passed": self.qa_ar.passed,
                "failures": [
                    {"check": c.name, "detail": c.detail}
                    for c in self.qa_ar.failures
                ],
            }
        return payload


def append_run_log(payload: dict[str, Any]) -> Path:
    """Append one JSON line to the run log."""
    path = runs_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return path


def _strip_audio(video_path: Path, output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    run_ffmpeg(
        ["-y", "-i", str(video_path), "-c:v", "copy", "-an", "-movflags", "+faststart", str(output_path)],
        "Muting source audio stream (R10)",
    )
    return output_path


def _extract_bilingual_segments(
    job: dict[str, Any],
    media_for_stt: Path,
    duration_seconds: float,
    audio_strategy: str,
    transcriber: Transcriber | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Produce (en_segments, ar_segments) handling Arabic source flip (Decision 3)."""
    lang = str(job.get("language_spoken") or "en").strip().lower()
    pre_supplied = job.get("transcript_segments")

    if isinstance(pre_supplied, list) and pre_supplied:
        base_segments = pre_supplied
    elif audio_strategy in (STRATEGY_KEEP_ORIGINAL, STRATEGY_SEPARATED_VOCALS) and bool(
        job.get("has_creator_speech", True)
    ):
        stt = transcriber or LocalWhisperTranscriber()
        transcript = stt.transcribe(media_for_stt, language=lang if lang in ("en", "ar") else None)
        base_segments = transcript.get("segments") or []
    else:
        base_segments = []

    if not base_segments:
        base_segments = fallback_segments_from_job(job, duration_seconds)

    glossary = load_glossary()

    # Arabic source flip when source audio retained and spoken language is Arabic
    if (
        lang == "ar"
        and audio_strategy in (STRATEGY_KEEP_ORIGINAL, STRATEGY_SEPARATED_VOCALS)
        and base_segments
    ):
        ar_segments = list(base_segments)
        en_segments = [
            {
                "start": seg["start"],
                "end": seg["end"],
                "text": translate_to_english(str(seg.get("text") or ""), glossary=glossary),
            }
            for seg in base_segments
        ]
        return en_segments, ar_segments

    en_segments = list(base_segments)
    ar_segments = [
        {
            "start": seg["start"],
            "end": seg["end"],
            "text": translate_to_arabic(str(seg.get("text") or ""), glossary=glossary),
        }
        for seg in base_segments
    ]
    return en_segments, ar_segments


def render_job(
    job: dict[str, Any],
    dry_run: bool = False,
    ingestion_registry: IngestionRegistry | None = None,
    separator: VocalSeparator | None = None,
    tts_provider: TTSProvider | None = None,
    hook_generator: HookGenerator | None = None,
    transcriber: Transcriber | None = None,
    sync_db: bool = True,
) -> RenderResult:
    """Render dual EN & AR universal-master shorts for a single job."""
    job_id = str(job.get("id") or "unnamed-job")
    result = RenderResult(job_id=job_id, status=STATUS_PLANNED)

    try:
        report = validate_job_gates(job)
    except GateValidationError as exc:
        result.status = STATUS_BLOCKED
        result.error = "; ".join(exc.failures)
        result.stages.append(StageResult("gates", "blocked", result.error))
        append_run_log(result.to_log())
        return result

    result.warnings.extend(report.warnings)
    result.stages.append(
        StageResult(
            "gates",
            "passed",
            f"{len(report.passed)} checks passed, {len(report.warnings)} warning(s)",
        )
    )

    # Mandatory hook_agent generation + gate (Decision 6)
    enriched_job, hook_pair = run_hook_agent(job, generator=hook_generator)
    try:
        validate_hook_gates(enriched_job)
    except GateValidationError as exc:
        result.status = STATUS_BLOCKED
        result.error = "; ".join(exc.failures)
        result.stages.append(StageResult("hook_agent", "blocked", result.error))
        append_run_log(result.to_log())
        return result
    result.stages.append(
        StageResult(
            "hook_agent",
            "ok",
            f"en={hook_pair.hook_text_en!r}, ar={hook_pair.hook_text_ar!r} "
            f"({hook_pair.start_seconds:.1f}s-{hook_pair.end_seconds:.1f}s)",
        )
    )

    # Pluggable ingestion contract (Decision 2)
    registry = ingestion_registry or IngestionRegistry()
    receipt = registry.ingest(enriched_job, probe_duration=not dry_run)
    if receipt is None:
        result.status = STATUS_AWAITING_SOURCE
        result.error = f"Source file not available locally: {enriched_job.get('source_file')!r}"
        result.stages.append(StageResult("ingestion", "missing", result.error))
        append_run_log(result.to_log())
        return result

    enriched_job = receipt.apply_to_job(enriched_job)
    result.stages.append(
        StageResult(
            "ingestion",
            "ok",
            f"method={receipt.source_acquisition_method}, sha256={receipt.source_sha256[:12]}...",
            receipt.source_file_relative,
        )
    )

    if dry_run:
        result.status = STATUS_PLANNED
        result.audio_muted = is_music_audible(enriched_job) and not bool(
            enriched_job.get("has_creator_speech", True)
        )
        result.stages.append(
            StageResult("plan", "planned", _describe_plan(enriched_job, result.audio_muted))
        )
        return result

    started = time.perf_counter()

    try:
        policy = load_policy()
        master = universal_safe_zone(policy)
        work_dir = out_dir() / job_id
        work_dir.mkdir(parents=True, exist_ok=True)

        # Keep audio at cut if speech might be separated or kept; mute immediately only if music w/o speech & w/o TTS
        has_music = is_music_audible(enriched_job)
        has_speech = bool(enriched_job.get("has_creator_speech", True))
        use_vo = bool(enriched_job.get("use_ai_voiceover", False))
        cut_mute = has_music and not has_speech and not use_vo

        cut_path = work_dir / "cut.mp4"
        cut_info = cut_excerpt(
            str(receipt.resolved_path),
            str(cut_path),
            float(enriched_job["start_time"]),
            float(enriched_job["end_time"]),
            mute_audio=cut_mute,
        )
        result.stages.append(
            StageResult("cut", "ok", cut_info.describe(), to_relative_path(cut_path))
        )

        # Universal 9:16 reframe
        reframed_path = work_dir / "vertical.mp4"
        reframe_9_16(
            str(cut_path),
            str(reframed_path),
            x_offset_ratio=float(enriched_job.get("x_offset_ratio", 0.5) or 0.5),
            width=master.width,
            height=master.height,
        )
        result.stages.append(
            StageResult(
                "reframe",
                "ok",
                f"{master.width}x{master.height} (union safe top={master.top_safe_pct:.0f}%, "
                f"bottom={master.bottom_safe_pct:.0f}%, right={master.right_safe_pct:.0f}%)",
                to_relative_path(reframed_path),
            )
        )

        # Decision 4 audio routing (separation -> TTS ducking fallback -> mute)
        audio_outcome = resolve_audio_for_job(
            enriched_job,
            cut_path,
            work_dir,
            separator=separator,
            tts_provider=tts_provider,
        )
        result.audio_strategy = audio_outcome.strategy
        result.audio_muted = not audio_outcome.expect_audio_stream
        result.warnings.extend(audio_outcome.warnings)

        audio_ready_path = work_dir / "vertical_audio.mp4"
        if audio_outcome.audio_path is not None:
            mux_audio_track(reframed_path, audio_outcome.audio_path, audio_ready_path)
        elif not audio_outcome.expect_audio_stream:
            _strip_audio(reframed_path, audio_ready_path)
        else:
            audio_ready_path = reframed_path

        result.stages.append(
            StageResult(
                "audio",
                "ok",
                f"strategy={audio_outcome.strategy}, expect_audio={audio_outcome.expect_audio_stream}",
            )
        )

        # Decision 1 source-type attribution overlay inside top safe zone (15%)
        credit_text = generate_credit_text(
            str(enriched_job.get("creator_name") or ""),
            enriched_job.get("creator_channel_url"),
            source_type=str(enriched_job.get("source_type") or "creator_clip"),
        )
        credited_path = work_dir / "credited.mp4"
        burn_credit_overlay(
            str(audio_ready_path),
            str(credited_path),
            credit_text,
            top_margin_pct=master.top_safe_pct,
            video_height=master.height,
        )
        result.stages.append(
            StageResult(
                "credit",
                "ok",
                credit_text or "(operator_original: bypassed)",
                to_relative_path(credited_path),
            )
        )

        # Captions & dynamic removal contact metadata
        result.captions = format_caption_credit(enriched_job, policy=policy)
        (work_dir / "captions.json").write_text(
            json.dumps(result.captions, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        # Dual-variant EN & AR hook banners + subtitles (Decisions 3 & 6)
        en_segments, ar_segments = _extract_bilingual_segments(
            enriched_job,
            audio_ready_path,
            cut_info.duration_seconds,
            audio_outcome.strategy,
            transcriber=transcriber,
        )

        # English variant: <job_id>_en.mp4
        hook_en_path = work_dir / "hook_en.mp4"
        burn_hook_banner(
            str(credited_path),
            str(hook_en_path),
            hook_pair.hook_text_en,
            start_seconds=hook_pair.start_seconds,
            end_seconds=min(hook_pair.end_seconds, cut_info.duration_seconds),
            top_margin_pct=master.top_safe_pct,
            video_height=master.height,
            prefer_arabic=False,
        )
        final_en = work_dir / f"{job_id}_en.mp4"
        if en_segments:
            ass_en = generate_english_ass_subtitles(
                en_segments,
                work_dir / f"{job_id}_en.ass",
                width=master.width,
                height=master.height,
                bottom_margin_pct=master.bottom_safe_pct,
                right_margin_pct=master.right_safe_pct,
            )
            burn_ass_subtitles(hook_en_path, ass_en, final_en)
        else:
            hook_en_path.replace(final_en)

        # Arabic variant: <job_id>_ar.mp4
        hook_ar_path = work_dir / "hook_ar.mp4"
        burn_hook_banner(
            str(credited_path),
            str(hook_ar_path),
            hook_pair.hook_text_ar,
            start_seconds=hook_pair.start_seconds,
            end_seconds=min(hook_pair.end_seconds, cut_info.duration_seconds),
            top_margin_pct=master.top_safe_pct,
            video_height=master.height,
            prefer_arabic=True,
        )
        final_ar = work_dir / f"{job_id}_ar.mp4"
        if ar_segments:
            ass_ar = generate_arabic_ass_subtitles(
                ar_segments,
                work_dir / f"{job_id}_ar.ass",
                width=master.width,
                height=master.height,
                bottom_margin_pct=master.bottom_safe_pct,
                right_margin_pct=master.right_safe_pct,
            )
            burn_ass_subtitles(hook_ar_path, ass_ar, final_ar)
        else:
            hook_ar_path.replace(final_ar)

        result.output_en_path = to_relative_path(final_en)
        result.output_ar_path = to_relative_path(final_ar)
        result.output_path = result.output_en_path
        result.stages.append(
            StageResult(
                "dual_variants",
                "ok",
                f"en={result.output_en_path}, ar={result.output_ar_path}",
            )
        )

        # Universal safe-zone QA on BOTH final renders
        qa_en, qa_ar = run_dual_variant_qa(
            final_en,
            final_ar,
            expected_width=master.width,
            expected_height=master.height,
            max_duration_seconds=master.max_duration_seconds,
            expect_audio=audio_outcome.expect_audio_stream,
            frame_budget_seconds=policy.limits.max_excerpt_seconds,
            top_safe_pct=master.top_safe_pct,
            bottom_safe_pct=master.bottom_safe_pct,
            right_safe_pct=master.right_safe_pct,
        )
        result.qa_en = qa_en
        result.qa_ar = qa_ar
        result.qa = qa_en if not qa_en.passed else qa_ar
        qa_passed = qa_en.passed and qa_ar.passed

        result.stages.append(
            StageResult(
                "qa",
                "ok" if qa_passed else "failed",
                f"en={'pass' if qa_en.passed else 'fail'}, ar={'pass' if qa_ar.passed else 'fail'}",
            )
        )
        result.status = STATUS_SUCCESS if qa_passed else STATUS_QA_FAILED

        if sync_db:
            _sync_render_to_db(enriched_job, result, qa_passed)

    except (MediaToolError, FileNotFoundError, ValueError) as exc:
        result.status = STATUS_FAILED
        result.error = str(exc)
        result.stages.append(StageResult("render", "failed", str(exc)))

    result.execution_seconds = time.perf_counter() - started
    append_run_log(result.to_log())
    return result


def _sync_render_to_db(
    job: dict[str, Any],
    result: RenderResult,
    qa_passed: bool,
) -> None:
    repo = SqliteCandidateRepository()
    job_id = str(job.get("id") or result.job_id)
    if repo.get_candidate(job_id) is None:
        repo.save_candidate(
            {
                "candidate_id": job_id,
                "status": "rendered",
                "input": job,
                "warnings": result.warnings,
            }
        )
    repo.record_render_outputs(
        candidate_id=job_id,
        output_en=result.output_en_path,
        output_ar=result.output_ar_path,
        audio_strategy=result.audio_strategy,
        qa_passed=qa_passed,
    )


def _describe_plan(job: dict[str, Any], muted: bool) -> str:
    policy = load_policy()
    master = universal_safe_zone(policy)
    return (
        f"cut {float(job['start_time']):.1f}s-{float(job['end_time']):.1f}s, "
        f"universal {master.width}x{master.height} "
        f"(top>={master.top_safe_pct:.0f}%, bottom>={master.bottom_safe_pct:.0f}%, "
        f"right>={master.right_safe_pct:.0f}%), "
        f"dual outputs=_en.mp4 + _ar.mp4, audio={'muted' if muted else 'active'}"
    )


def environment_report() -> dict[str, Any]:
    """Facts worth recording before a render run."""
    try:
        policy = load_policy()
        master = universal_safe_zone(policy)
        platforms = policy.platform_names()
        limits = {
            "max_excerpt_seconds": policy.limits.max_excerpt_seconds,
            "max_cutscene_ratio": policy.limits.max_cutscene_ratio,
            "universal_width": master.width,
            "universal_height": master.height,
            "universal_max_duration": master.max_duration_seconds,
            "top_safe_pct": master.top_safe_pct,
            "bottom_safe_pct": master.bottom_safe_pct,
            "right_safe_pct": master.right_safe_pct,
            "commercial_use": policy.governance.commercial_use,
            "take2_outreach_required": policy.governance.take2_outreach_required,
            "take2_outreach_status": policy.governance.take2_outreach_status,
            "removal_contact_email": policy.governance.removal_contact_email,
        }
    except Exception as exc:  # noqa: BLE001
        platforms = []
        limits = {"error": str(exc)}

    return {
        "ffmpeg": tool_versions(),
        "platforms": platforms,
        "limits": limits,
    }
