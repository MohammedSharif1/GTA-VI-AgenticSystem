"""Dedicated hook banner generator and safe-zone overlay (Decision 6).

Generates a punchy opening banner title displayed during the first 1-3 seconds
of the video in BOTH English (``hook_text_en``) and Modern Standard Arabic
(``hook_text_ar``), constrained strictly to the universal safe zone.
"""

import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from src.ffmpeg_tools import MediaInfo, probe_media, run_ffmpeg
from src.fonts import ffmpeg_font_path, resolve_font
from src.policy import load_series_templates, resolve_category

MAX_HOOK_CHARS_EN = 55
MAX_HOOK_CHARS_AR = 55
DEFAULT_HOOK_WINDOW = (0.0, 3.0)

_EN_PREFIXES: dict[str, str] = {
    "new_discovery": "HIDDEN FIND:",
    "fast_guide": "FAST GUIDE:",
    "patch_change": "NEW PATCH CHANGE:",
    "funny_moment": "WAIT FOR THIS:",
    "other_useful": "GTA VI TIP:",
}

_AR_PREFIXES: dict[str, str] = {
    "new_discovery": "اكتشاف سري:",
    "fast_guide": "شرح سريع:",
    "patch_change": "تحديث جديد:",
    "funny_moment": "شاهد هذه اللحظة:",
    "other_useful": "نصيحة مهمة:",
}


@dataclass(frozen=True)
class HookPair:
    """Bilingual opening hook banner text and display window."""

    hook_text_en: str
    hook_text_ar: str
    start_seconds: float = 0.0
    end_seconds: float = 3.0


class HookGenerator(Protocol):
    """Interface allowing deterministic or free-local-LLM hook generation."""

    def generate(self, job: dict[str, Any]) -> HookPair: ...


def _compact_phrase(text: str, max_chars: int) -> str:
    clean = " ".join((text or "").strip().split())
    if len(clean) <= max_chars:
        return clean
    trimmed = clean[: max_chars - 1].rsplit(" ", 1)[0]
    return (trimmed or clean[: max_chars - 1]) + "…"


class TemplateHookGenerator:
    """Zero-cost deterministic hook generator aligned with ``series_templates.yaml``."""

    def generate(self, job: dict[str, Any]) -> HookPair:
        category = resolve_category(job.get("category") or job.get("series")) or "other_useful"
        start, end = DEFAULT_HOOK_WINDOW
        try:
            templates = load_series_templates()
            if category in templates:
                tpl = templates[category]
                start, end = tpl.hook_start_seconds, tpl.hook_end_seconds
        except Exception:
            pass

        topic = str(job.get("topic_summary") or job.get("claim_text") or "GTA VI Moment").strip()
        existing_en = str(job.get("hook_text_en") or job.get("hook_text") or "").strip()
        existing_ar = str(job.get("hook_text_ar") or "").strip()

        en_prefix = _EN_PREFIXES.get(category, "GTA VI:")
        ar_prefix = _AR_PREFIXES.get(category, "GTA VI:")

        hook_en = existing_en or _compact_phrase(
            f"{en_prefix} {topic}".upper(), MAX_HOOK_CHARS_EN
        )

        if existing_ar:
            hook_ar = existing_ar
        else:
            from src.arabic import translate_to_arabic

            translated_topic = translate_to_arabic(topic)
            hook_ar = _compact_phrase(f"{ar_prefix} {translated_topic}", MAX_HOOK_CHARS_AR)

        return HookPair(
            hook_text_en=hook_en,
            hook_text_ar=hook_ar,
            start_seconds=start,
            end_seconds=end,
        )


def run_hook_agent(
    job: dict[str, Any],
    generator: HookGenerator | None = None,
) -> tuple[dict[str, Any], HookPair]:
    """Populate ``hook_text_en`` and ``hook_text_ar`` on ``job`` if missing."""
    gen = generator or TemplateHookGenerator()
    pair = gen.generate(job)
    updated = dict(job)
    if not updated.get("hook_text_en"):
        updated["hook_text_en"] = pair.hook_text_en
    if not updated.get("hook_text_ar"):
        updated["hook_text_ar"] = pair.hook_text_ar
    return updated, pair


def _escape_filter_path(path: Path) -> str:
    return str(path).replace("\\", "/").replace(":", "\\:")


def burn_hook_banner(
    input_path: str,
    output_path: str,
    hook_text: str,
    start_seconds: float = 0.0,
    end_seconds: float = 3.0,
    top_margin_pct: float = 15.0,
    video_height: int = 1920,
    prefer_arabic: bool = False,
) -> MediaInfo:
    """Burn the opening 1-3s hook banner inside the universal safe zone."""
    source = Path(input_path)
    if not source.is_file():
        raise FileNotFoundError(f"Source file not found: {source}")
    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)

    font_file = resolve_font(prefer_arabic=prefer_arabic)
    # Place hook banner just below the top attribution safe margin
    y = int(round(video_height * (top_margin_pct / 100.0))) + 70

    with tempfile.TemporaryDirectory(prefix="findfeed-hook-") as temp_dir:
        text_file = Path(temp_dir) / "hook.txt"
        text_file.write_text(hook_text.strip(), encoding="utf-8")

        drawtext = (
            f"drawtext=fontfile='{ffmpeg_font_path(font_file)}'"
            f":textfile='{_escape_filter_path(text_file)}'"
            f":fontcolor=yellow:fontsize=46"
            f":box=1:boxcolor=black@0.72:boxborderw=18"
            f":x=(w-text_w)/2:y={y}"
            f":enable='between(t,{start_seconds:.2f},{end_seconds:.2f})'"
        )
        args = [
            "-y",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-vf",
            drawtext,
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
            str(destination),
        ]
        run_ffmpeg(args, "Burning opening hook banner")

    return probe_media(destination)
