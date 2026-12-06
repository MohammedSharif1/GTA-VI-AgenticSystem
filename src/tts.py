"""Free zero-API-key TTS provider standardized on ``edge-tts``.

Decision 4 lock:
- Free, zero API key required (``edge-tts``).
- English narrator voice (e.g. ``en-US-AndrewNeural`` or ``en-US-GuyNeural``)
  used across BOTH ``_en.mp4`` and ``_ar.mp4`` when AI narration is active.
"""

import asyncio
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

DEFAULT_TTS_VOICE = "en-US-AndrewNeural"
ALLOWED_NARRATOR_VOICES: tuple[str, ...] = (
    "en-US-AndrewNeural",
    "en-US-GuyNeural",
)


class TTSUnavailableError(RuntimeError):
    """Raised when ``edge-tts`` cannot run in the current environment."""


@dataclass(frozen=True)
class TTSResult:
    """Output artifact and metadata from speech synthesis."""

    audio_path: Path
    voice: str
    text: str
    provider: str = "edge-tts"


class TTSProvider(Protocol):
    """Abstract interface for voiceover synthesis."""

    def synthesize(self, text: str, output_path: Path | str, voice: str | None = None) -> TTSResult: ...


def resolve_narrator_voice(requested: str | None = None) -> str:
    """Validate and select the standardized English narrator voice."""
    voice = (requested or os.getenv("TTS_VOICE") or DEFAULT_TTS_VOICE).strip()
    if voice not in ALLOWED_NARRATOR_VOICES:
        return DEFAULT_TTS_VOICE
    return voice


def build_narration_script(job: dict[str, Any]) -> str:
    """Compose a concise English narration script explaining the clip."""
    parts: list[str] = []
    for key in ("hook_text_en", "hook_text", "context_line", "claim_text", "topic_summary", "closing_line"):
        val = str(job.get(key) or "").strip()
        if val and val not in parts:
            parts.append(val.rstrip(".") + ".")
    return " ".join(parts) if parts else "Check out this GTA VI moment."


class EdgeTTSProvider:
    """Zero-cost TTS provider backed by Microsoft Edge's ``edge-tts``."""

    def synthesize(
        self,
        text: str,
        output_path: Path | str,
        voice: str | None = None,
    ) -> TTSResult:
        clean_text = (text or "").strip()
        if not clean_text:
            raise ValueError("Cannot synthesize empty narration text.")

        selected_voice = resolve_narrator_voice(voice)
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)

        # Prefer Python library if installed
        try:
            import edge_tts  # type: ignore[import-not-found]

            async def _run() -> None:
                comm = edge_tts.Communicate(clean_text, selected_voice)
                await comm.save(str(dest))

            asyncio.run(_run())
            return TTSResult(audio_path=dest, voice=selected_voice, text=clean_text)
        except ImportError:
            pass

        # Fallback to edge-tts CLI binary if installed globally
        binary = shutil.which("edge-tts")
        if binary:
            res = subprocess.run(
                [binary, "--voice", selected_voice, "--text", clean_text, "--write-media", str(dest)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=120,
            )
            if res.returncode != 0:
                raise TTSUnavailableError(f"edge-tts CLI failed: {res.stderr.strip()}")
            return TTSResult(audio_path=dest, voice=selected_voice, text=clean_text)

        raise TTSUnavailableError(
            "edge-tts is not installed. Install with `pip install edge-tts` "
            "(free, zero API key required)."
        )
