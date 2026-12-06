"""Zero-cost speech transcription, subtitle formatting, and burn-in.

Supports:
- Local open-source transcription (``faster-whisper`` or ``whisper`` CLI, $0)
- Pre-supplied segments or narration fallback when local Whisper isn't installed
- Universal safe-zone ASS subtitle styling (1080x1920, bottom 22%, right 15%)
"""

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Protocol

from src.ffmpeg_tools import MediaInfo, probe_media, run_ffmpeg


class Transcriber(Protocol):
    """Abstract interface for speech-to-text transcription."""

    def transcribe(self, media_path: Path, language: str | None = None) -> dict[str, Any]: ...


class LocalWhisperTranscriber:
    """Zero-cost local Whisper transcriber (``faster-whisper`` or ``whisper`` CLI)."""

    def __init__(self, model_size: str = "base") -> None:
        self.model_size = model_size

    def transcribe(self, media_path: Path, language: str | None = None) -> dict[str, Any]:
        # 1. Try faster-whisper Python package (CPU/GPU local)
        try:
            from faster_whisper import WhisperModel  # type: ignore[import-not-found]

            model = WhisperModel(self.model_size, device="cpu", compute_type="int8")
            segs, info = model.transcribe(str(media_path), language=language)
            parsed = [
                {"start": float(s.start), "end": float(s.end), "text": s.text.strip()}
                for s in segs
                if s.text.strip()
            ]
            return {"language": info.language or (language or "en"), "segments": parsed}
        except ImportError:
            pass

        # 2. Try openai-whisper CLI locally
        binary = shutil.which("whisper")
        if binary:
            with tempfile.TemporaryDirectory(prefix="findfeed-whisper-") as tmp_dir:
                cmd = [
                    binary,
                    str(media_path),
                    "--model",
                    self.model_size,
                    "--output_format",
                    "json",
                    "--output_dir",
                    tmp_dir,
                ]
                if language:
                    cmd.extend(["--language", language])
                proc = subprocess.run(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=600
                )
                if proc.returncode == 0:
                    json_out = Path(tmp_dir) / f"{media_path.stem}.json"
                    if json_out.is_file():
                        data = json.loads(json_out.read_text(encoding="utf-8"))
                        return {
                            "language": data.get("language", language or "en"),
                            "segments": [
                                {
                                    "start": float(s["start"]),
                                    "end": float(s["end"]),
                                    "text": str(s["text"]).strip(),
                                }
                                for s in (data.get("segments") or [])
                                if str(s.get("text") or "").strip()
                            ],
                        }

        return {"language": language or "en", "segments": []}


def fallback_segments_from_job(job: dict[str, Any], duration_seconds: float) -> list[dict[str, Any]]:
    """Build timed caption segments from job editorial lines when no transcript exists."""
    raw_lines = [
        str(job.get("context_line") or "").strip(),
        str(job.get("claim_text") or job.get("topic_summary") or "").strip(),
        str(job.get("closing_line") or "").strip(),
    ]
    lines = [line for line in raw_lines if line]
    if not lines:
        return []
    span = max(duration_seconds, 3.0)
    slice_len = span / len(lines)
    return [
        {
            "start": round(idx * slice_len, 2),
            "end": round((idx + 1) * slice_len, 2),
            "text": line,
        }
        for idx, line in enumerate(lines)
    ]


def generate_srt(segments: list[dict[str, Any]], output_path: str | Path) -> str:
    """Generate standard SRT file from timestamped segments."""
    out_p = Path(output_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    def format_ts(seconds: float) -> str:
        hrs = int(seconds // 3600)
        mins = int((seconds % 3600) // 60)
        secs = int(seconds % 60)
        millis = int((seconds - int(seconds)) * 1000)
        return f"{hrs:02d}:{mins:02d}:{secs:02d},{millis:03d}"

    lines = []
    for idx, seg in enumerate(segments, start=1):
        start = format_ts(float(seg["start"]))
        end = format_ts(float(seg["end"]))
        text = str(seg["text"]).strip()
        lines.append(f"{idx}\n{start} --> {end}\n{text}\n")

    out_p.write_text("\n".join(lines), encoding="utf-8")
    return str(out_p)


def format_ass_ts(seconds: float) -> str:
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    centis = int((seconds - int(seconds)) * 100)
    return f"{hrs:d}:{mins:02d}:{secs:02d}.{centis:02d}"


def wrap_caption_lines(text: str, max_chars: int = 35, max_lines: int = 2) -> str:
    """Wrap caption text cleanly within ``max_chars`` per line and ``max_lines``."""
    words = " ".join((text or "").split()).split(" ")
    if not words or words == [""]:
        return ""
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if len(candidate) <= max_chars or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
            if len(lines) >= max_lines - 1:
                break
    if current and len(lines) < max_lines:
        # Append remaining words into last line if truncated
        used = sum(len(l.split()) for l in lines)
        rest = " ".join(words[used:])
        lines.append(rest[:max_chars] if len(rest) > max_chars else rest)
    return r"\N".join(lines[:max_lines])


def generate_english_ass_subtitles(
    segments: list[dict[str, Any]],
    output_path: str | Path,
    width: int = 1080,
    height: int = 1920,
    bottom_margin_pct: float = 22.0,
    right_margin_pct: float = 15.0,
    font_name: str = "Arial",
) -> Path:
    """Generate ASS subtitles strictly inside the universal safe zone."""
    out_p = Path(output_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    margin_v = int(round(height * (bottom_margin_pct / 100.0))) + 20
    margin_r = int(round(width * (right_margin_pct / 100.0)))
    margin_l = 48

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: EnglishDefault,{font_name},48,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,3,2,2,{margin_l},{margin_r},{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []
    for seg in segments:
        start = format_ass_ts(float(seg["start"]))
        end = format_ass_ts(float(seg["end"]))
        wrapped = wrap_caption_lines(str(seg.get("text") or ""), max_chars=36, max_lines=2)
        if wrapped:
            events.append(f"Dialogue: 0,{start},{end},EnglishDefault,,0,0,0,,{wrapped}")

    out_p.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return out_p


def burn_ass_subtitles(
    input_path: Path | str,
    ass_path: Path | str,
    output_path: Path | str,
) -> MediaInfo:
    """Burn an ASS subtitle file into ``input_path`` via FFmpeg ``libass``."""
    source = Path(input_path)
    subs = Path(ass_path)
    dest = Path(output_path)
    if not source.is_file():
        raise FileNotFoundError(f"Video file not found: {source}")
    if not subs.is_file():
        raise FileNotFoundError(f"Subtitle file not found: {subs}")
    dest.parent.mkdir(parents=True, exist_ok=True)

    escaped_ass = str(subs.resolve()).replace("\\", "/").replace(":", "\\:")
    args = [
        "-y",
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-vf",
        f"ass='{escaped_ass}'",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        str(dest),
    ]
    run_ffmpeg(args, f"Burning ASS subtitles ({subs.name})")
    return probe_media(dest)
