"""On-screen source credit overlay and dynamic caption attribution.

Enforces Decision 1 (Source Polymorphism), Decision 5 (Universal Safe Zone),
and Decision 10 (Dynamic ``REMOVAL_CONTACT_EMAIL`` injection):
- ``operator_original``: returns ``None`` (bypasses third-party creator attribution).
- ``official_rockstar``: returns ``"Source: Rockstar Games"``.
- ``creator_clip``: returns ``"Source: <Name> (@handle)"``.
"""

import tempfile
from pathlib import Path
from typing import Any

from src.ffmpeg_tools import MediaInfo, probe_media, run_ffmpeg
from src.fonts import ffmpeg_font_path, resolve_font
from src.policy import Policy, get_removal_contact_email

DEFAULT_FONT_SIZE = 38
DEFAULT_BOX_OPACITY = 0.55
# Universal safe-zone top margin (Decision 5 Option A)
DEFAULT_TOP_MARGIN_PCT = 15.0
DEFAULT_VIDEO_HEIGHT = 1920

AUDIO_CODEC_ARGS = ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]

ROCKSTAR_NAMES = {
    "rockstar",
    "rockstar games",
    "official",
    "rockstar games official",
}


def generate_credit_text(
    creator_name: str,
    channel_url: str | None = None,
    source_type: str = "creator_clip",
) -> str | None:
    """Build the on-screen credit line according to ``source_type``.

    Returns ``None`` for ``operator_original`` so no creator attribution overlay
    is burned onto the operator's own gameplay.
    """
    st = (source_type or "creator_clip").strip()
    if st == "operator_original":
        return None
    if st == "official_rockstar":
        return "Source: Rockstar Games"

    name = (creator_name or "").strip()
    if not name:
        return "Source: unknown creator"
    if name.lower() in ROCKSTAR_NAMES:
        return "Source: Rockstar Games"
    handle = _handle_from_url(channel_url)
    if handle and handle.lstrip("@").lower() not in name.lower():
        return f"Source: {name} ({handle})"
    return f"Source: {name}"


def format_caption_credit(
    job: dict[str, Any],
    policy: Policy | None = None,
) -> dict[str, str]:
    """Generate dynamic English & Arabic captions injecting ``REMOVAL_CONTACT_EMAIL``."""
    email = get_removal_contact_email(policy)
    source_type = str(job.get("source_type") or "creator_clip")
    source_url = str(job.get("source_url") or "").strip()

    if source_type == "operator_original":
        return {
            "en": (
                "Original gameplay by The Find Feed.\n"
                "Game: Grand Theft Auto VI by Rockstar Games.\n"
                f"Questions or removal requests? Contact {email}."
            ),
            "ar": (
                "لقطة أصلية من قناة The Find Feed.\n"
                "اللعبة: Grand Theft Auto VI من Rockstar Games.\n"
                f"للتواصل أو طلبات الإزالة: {email}."
            ),
        }

    creator_label = (
        "Rockstar Games"
        if source_type == "official_rockstar"
        else str(job.get("creator_name") or "Creator").strip()
    )
    url_suffix = f" — {source_url}" if source_url else ""

    return {
        "en": (
            f"Clip from {creator_label}{url_suffix}. Credit to the creator.\n"
            "Game: Grand Theft Auto VI by Rockstar Games.\n"
            f"Want a clip removed? Contact {email}."
        ),
        "ar": (
            f"المقطع من {creator_label}{url_suffix}. الفضل لصاحب المقطع.\n"
            "اللعبة: Grand Theft Auto VI من Rockstar Games.\n"
            f"لطلب إزالة المقطع تواصل معنا: {email}."
        ),
    }


def render_attribution_markdown(
    attribution_doc_path: Path | str,
    policy: Policy | None = None,
) -> str:
    """Inject live ``REMOVAL_CONTACT_EMAIL`` into ``docs/attribution.md`` templates."""
    email = get_removal_contact_email(policy)
    raw = Path(attribution_doc_path).read_text(encoding="utf-8")
    return raw.replace("{removal_contact_email}", email)


def _handle_from_url(channel_url: str | None) -> str | None:
    if not channel_url:
        return None
    for segment in str(channel_url).rstrip("/").split("/"):
        if segment.startswith("@") and len(segment) > 1:
            return segment
    return None


def _escape_filter_path(path: Path) -> str:
    return str(path).replace("\\", "/").replace(":", "\\:")


def build_drawtext_filter(
    font_file: Path,
    text_file: Path,
    font_size: int,
    top_margin_pct: float,
    video_height: int,
    box_opacity: float,
) -> str:
    """Assemble the drawtext filter inside the universal top safe zone."""
    y = int(round(video_height * (top_margin_pct / 100.0)))
    return (
        f"drawtext=fontfile='{ffmpeg_font_path(font_file)}'"
        f":textfile='{_escape_filter_path(text_file)}'"
        f":fontcolor=white:fontsize={font_size}"
        f":box=1:boxcolor=black@{box_opacity:.2f}:boxborderw=14"
        f":x=(w-text_w)/2:y={y}"
    )


def burn_credit_overlay(
    input_path: str,
    output_path: str,
    credit_text: str | None,
    font_size: int = DEFAULT_FONT_SIZE,
    top_margin_pct: float = DEFAULT_TOP_MARGIN_PCT,
    video_height: int = DEFAULT_VIDEO_HEIGHT,
    box_opacity: float = DEFAULT_BOX_OPACITY,
) -> MediaInfo:
    """Burn ``credit_text`` into the top safe zone, or copy if ``credit_text`` is None."""
    source = Path(input_path)
    if not source.is_file():
        raise FileNotFoundError(f"Source file not found: {source}")

    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)

    # Bypass overlay cleanly for operator_original when credit_text is None
    if not credit_text:
        args = [
            "-y",
            "-i",
            str(source),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(destination),
        ]
        run_ffmpeg(args, "Copying video (operator_original bypasses credit overlay)")
        return probe_media(destination)

    font_file = resolve_font()
    with tempfile.TemporaryDirectory(prefix="findfeed-credit-") as temp_dir:
        text_file = Path(temp_dir) / "credit.txt"
        text_file.write_text(credit_text, encoding="utf-8")

        drawtext = build_drawtext_filter(
            font_file=font_file,
            text_file=text_file,
            font_size=font_size,
            top_margin_pct=top_margin_pct,
            video_height=video_height,
            box_opacity=box_opacity,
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
            *AUDIO_CODEC_ARGS,
            "-movflags",
            "+faststart",
            str(destination),
        ]
        run_ffmpeg(args, "Burning the source credit")

    return probe_media(destination)
