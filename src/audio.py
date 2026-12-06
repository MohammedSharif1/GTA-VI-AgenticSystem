"""Vocal separation, audio ducking fallback, and speech-preservation routing.

Enforces Decision 4:
1. When ``has_licensed_music == True`` AND ``has_creator_speech == True``:
   - First attempt local vocal/stem separation (``demucs`` / ``htdemucs`` ONNX).
   - Fallback rule: if separation fails or music bleeds through, mute the
     contaminated source audio, generate an English AI voiceover via
     ``edge-tts``, and apply FFmpeg volume envelope ducking / crossfades so
     clean game ambient/SFX audio occasionally fades in during non-music
     moments and smoothly ducks back down when the AI voiceover speaks.
2. When ``use_ai_voiceover == True`` without creator speech:
   - Generate English AI voiceover via ``edge-tts`` and duck background audio.
"""

import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from src.ffmpeg_tools import MediaToolError, run_ffmpeg
from src.paths import separated_media_dir
from src.tts import EdgeTTSProvider, TTSProvider, TTSUnavailableError, build_narration_script

STRATEGY_KEEP_ORIGINAL = "keep_original"
STRATEGY_SEPARATED_VOCALS = "separated_vocals"
STRATEGY_TTS_WITH_DUCKED_SFX = "tts_with_ducked_sfx"
STRATEGY_TTS_ONLY = "tts_only"
STRATEGY_MUTED_SILENT = "muted_silent"


@dataclass(frozen=True)
class SeparationResult:
    """Outcome of attempting local vocal/music stem separation."""

    succeeded: bool
    vocals_path: Path | None = None
    bleed_detected: bool = False
    detail: str = ""


@dataclass(frozen=True)
class AudioOutcome:
    """Resulting audio strategy and artifact for downstream muxing and QA."""

    strategy: str
    audio_path: Path | None
    expect_audio_stream: bool
    source_muted: bool
    warnings: list[str] = field(default_factory=list)


class VocalSeparator(Protocol):
    """Interface for local vocal/stem separation (e.g. Demucs / HTDemucs ONNX)."""

    def separate_vocals(self, media_path: Path, output_dir: Path) -> SeparationResult: ...


class DemucsSeparator:
    """Local open-source ``demucs`` (``htdemucs``) two-stem vocal separator."""

    def __init__(self, model_name: str = "htdemucs") -> None:
        self.model_name = model_name

    def separate_vocals(self, media_path: Path, output_dir: Path) -> SeparationResult:
        binary = shutil.which("demucs")
        if not binary:
            return SeparationResult(
                succeeded=False,
                detail="demucs binary not installed locally; falling back to TTS ducking.",
            )

        output_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            binary,
            "-n",
            self.model_name,
            "--two-stems=vocals",
            "-o",
            str(output_dir),
            str(media_path),
        ]
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=600,
            )
        except subprocess.SubprocessError as exc:
            return SeparationResult(succeeded=False, detail=f"demucs execution error: {exc}")

        if proc.returncode != 0:
            return SeparationResult(
                succeeded=False,
                detail=f"demucs exited {proc.returncode}: {proc.stderr[-300:]}",
            )

        vocals = output_dir / self.model_name / media_path.stem / "vocals.wav"
        if not vocals.is_file() or vocals.stat().st_size == 0:
            return SeparationResult(
                succeeded=False,
                detail="demucs finished but produced no vocals.wav stem.",
            )

        return SeparationResult(
            succeeded=True,
            vocals_path=vocals,
            bleed_detected=False,
            detail=f"Separated vocals via {self.model_name}",
        )


def build_ducking_filter_chain(
    ambient_windows: list[tuple[float, float]] | None = None,
    fade_seconds: float = 0.25,
) -> str:
    """Build FFmpeg filter_complex string for ambient SFX fade-in & VO ducking.

    Input 0: clean game ambient / SFX stream (or muted bed during music windows)
    Input 1: primary English AI voiceover stream

    During non-music ``ambient_windows`` (e.g. ``[(0.0, 2.0), (14.0, 17.5)]``),
    ambient audio smoothly fades in via volume envelopes and ``sidechaincompress``
    automatically ducks it whenever the AI voiceover speaks.
    """
    windows = ambient_windows or []
    if windows:
        window_expr = "+".join(
            f"between(t,{max(0.0, float(s)):.2f},{max(0.0, float(e)):.2f})"
            for s, e in windows
            if float(e) > float(s)
        )
        gate_expr = f"if({window_expr},0.75,0.0)" if window_expr else "0.25"
    else:
        gate_expr = "0.25"

    return (
        f"[0:a]volume='{gate_expr}':eval=frame,"
        f"afade=t=in:st=0:d={fade_seconds:.2f}[amb];"
        "[1:a]asplit=2[vo_sc][vo_mix];"
        "[amb][vo_sc]sidechaincompress=threshold=0.03:ratio=8:attack=25:release=350[ducked];"
        "[ducked][vo_mix]amix=inputs=2:duration=longest:dropout_transition=2[aout]"
    )


def mix_voiceover_with_ducking(
    voiceover_audio: Path,
    output_audio: Path,
    ambient_source: Path | None = None,
    ambient_windows: list[tuple[float, float]] | None = None,
) -> Path:
    """Produce final mixed audio with AI voiceover and ducked ambient SFX."""
    output_audio.parent.mkdir(parents=True, exist_ok=True)
    if ambient_source is None or not ambient_source.is_file():
        args = [
            "-y",
            "-i",
            str(voiceover_audio),
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-ac",
            "2",
            str(output_audio),
        ]
        run_ffmpeg(args, "Encoding AI voiceover track")
        return output_audio

    filter_complex = build_ducking_filter_chain(ambient_windows=ambient_windows)
    args = [
        "-y",
        "-i",
        str(ambient_source),
        "-i",
        str(voiceover_audio),
        "-filter_complex",
        filter_complex,
        "-map",
        "[aout]",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        "48000",
        "-ac",
        "2",
        str(output_audio),
    ]
    run_ffmpeg(args, "Mixing AI voiceover with ducked ambient SFX")
    return output_audio


def mux_audio_track(video_path: Path, audio_path: Path, output_path: Path) -> Path:
    """Replace video's audio stream with ``audio_path``."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    args = [
        "-y",
        "-i",
        str(video_path),
        "-i",
        str(audio_path),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-shortest",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    run_ffmpeg(args, "Muxing processed audio track")
    return output_path


def resolve_audio_for_job(
    job: dict[str, Any],
    cut_video_path: Path,
    work_dir: Path,
    separator: VocalSeparator | None = None,
    tts_provider: TTSProvider | None = None,
) -> AudioOutcome:
    """Execute the Decision 4 audio tree for a cut video excerpt."""
    has_music = bool(
        job.get("licensed_music_audible")
        or job.get("has_licensed_music")
        or job.get("licensed_music_present")
        or False
    )
    has_speech = bool(job.get("has_creator_speech", True))
    use_ai_vo = bool(job.get("use_ai_voiceover", False))
    warnings: list[str] = []

    sep = separator or DemucsSeparator()
    tts = tts_provider or EdgeTTSProvider()
    ambient_windows_raw = job.get("clean_ambient_windows") or []
    ambient_windows: list[tuple[float, float]] = [
        (float(w[0]), float(w[1]))
        for w in ambient_windows_raw
        if isinstance(w, (list, tuple)) and len(w) == 2
    ]

    # Case 1: Creator speaking AND licensed music present -> try stem separation first
    if has_music and has_speech:
        sep_dir = separated_media_dir() / str(job.get("id") or cut_video_path.stem)
        sep_res = sep.separate_vocals(cut_video_path, sep_dir)
        if sep_res.succeeded and sep_res.vocals_path and not sep_res.bleed_detected:
            return AudioOutcome(
                strategy=STRATEGY_SEPARATED_VOCALS,
                audio_path=sep_res.vocals_path,
                expect_audio_stream=True,
                source_muted=False,
                warnings=[sep_res.detail],
            )

        # Fallback: mute contaminated source, generate English edge-tts VO + ducking
        warnings.append(
            f"Vocal separation fallback triggered ({sep_res.detail or 'bleed detected'}): "
            "muting contaminated source and falling back to free edge-tts English voiceover."
        )
        return _synthesize_fallback_audio(
            job=job,
            work_dir=work_dir,
            tts=tts,
            ambient_source=Path(str(job["clean_ambient_file"])) if job.get("clean_ambient_file") else None,
            ambient_windows=ambient_windows,
            warnings=warnings,
            source_muted=True,
        )

    # Case 2: Licensed music without creator speech (R10 mute + optional AI VO)
    if has_music and not has_speech:
        if use_ai_vo:
            return _synthesize_fallback_audio(
                job=job,
                work_dir=work_dir,
                tts=tts,
                ambient_source=Path(str(job["clean_ambient_file"])) if job.get("clean_ambient_file") else None,
                ambient_windows=ambient_windows,
                warnings=warnings,
                source_muted=True,
            )
        return AudioOutcome(
            strategy=STRATEGY_MUTED_SILENT,
            audio_path=None,
            expect_audio_stream=False,
            source_muted=True,
            warnings=["Licensed music present without speech; source audio muted (R10)."],
        )

    # Case 3: No licensed music, silent gameplay + AI voiceover requested
    if not has_speech and use_ai_vo:
        return _synthesize_fallback_audio(
            job=job,
            work_dir=work_dir,
            tts=tts,
            ambient_source=cut_video_path,
            ambient_windows=ambient_windows,
            warnings=warnings,
            source_muted=False,
        )

    # Case 4: Clean source audio (retain creator speech or clean gameplay)
    return AudioOutcome(
        strategy=STRATEGY_KEEP_ORIGINAL,
        audio_path=None,
        expect_audio_stream=True,
        source_muted=False,
        warnings=warnings,
    )


def _synthesize_fallback_audio(
    job: dict[str, Any],
    work_dir: Path,
    tts: TTSProvider,
    ambient_source: Path | None,
    ambient_windows: list[tuple[float, float]],
    warnings: list[str],
    source_muted: bool,
) -> AudioOutcome:
    narration = build_narration_script(job)
    raw_vo = work_dir / "voiceover_raw.mp3"
    mixed_vo = work_dir / "voiceover_mixed.m4a"
    try:
        tts_res = tts.synthesize(
            narration,
            raw_vo,
            voice=str(job.get("tts_voice") or "") or None,
        )
        if ambient_source is not None and ambient_source.is_file():
            try:
                mix_voiceover_with_ducking(
                    tts_res.audio_path,
                    mixed_vo,
                    ambient_source=ambient_source,
                    ambient_windows=ambient_windows,
                )
                return AudioOutcome(
                    strategy=STRATEGY_TTS_WITH_DUCKED_SFX,
                    audio_path=mixed_vo,
                    expect_audio_stream=True,
                    source_muted=source_muted,
                    warnings=warnings,
                )
            except MediaToolError as exc:
                warnings.append(f"Ambient ducking mix failed ({exc}); using voiceover only.")
        return AudioOutcome(
            strategy=STRATEGY_TTS_ONLY,
            audio_path=tts_res.audio_path,
            expect_audio_stream=True,
            source_muted=source_muted,
            warnings=warnings,
        )
    except TTSUnavailableError as exc:
        warnings.append(
            f"TTS unavailable ({exc}); keeping video muted for safety (R10)."
        )
        return AudioOutcome(
            strategy=STRATEGY_MUTED_SILENT,
            audio_path=None,
            expect_audio_stream=False,
            source_muted=True,
            warnings=warnings,
        )
