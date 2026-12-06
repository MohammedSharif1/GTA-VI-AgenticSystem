"""Technical QA for rendered universal-master vertical shorts.

Enforces Decision 5 Option A (Strictest Union Safe Zone across all four platforms):
- Dimensions: 1080x1920 (9:16)
- Duration: <= 60.0s final output (and <= 40.0s source excerpt budget)
- Safe margins verified in spec: top >= 15%, bottom >= 22%, right >= 15%
- Audio stream verified against intended audio strategy (kept/separated/TTS vs muted)
- Supports checking dual EN/AR rendered variants per job
"""

from dataclasses import dataclass, field
from pathlib import Path

from src.ffmpeg_tools import MediaInfo, MediaToolError, probe_media

MIN_DURATION_SECONDS = 1.0
EXPECTED_ASPECT_TOLERANCE = 0.01
REQUIRED_TOP_SAFE_PCT = 15.0
REQUIRED_BOTTOM_SAFE_PCT = 22.0
REQUIRED_RIGHT_SAFE_PCT = 15.0


@dataclass(frozen=True)
class Check:
    """One QA check and its outcome."""

    name: str
    passed: bool
    detail: str


@dataclass
class QaReport:
    """Collection of QA checks for one rendered file."""

    path: str
    info: MediaInfo | None = None
    checks: list[Check] = field(default_factory=list)

    def add(self, name: str, passed: bool, detail: str) -> None:
        self.checks.append(Check(name=name, passed=passed, detail=detail))

    @property
    def failures(self) -> list[Check]:
        return [check for check in self.checks if not check.passed]

    @property
    def passed(self) -> bool:
        return not self.failures

    def summary(self) -> str:
        if self.passed:
            return f"QA passed ({len(self.checks)} checks) for {self.path}"
        lines = [f"QA failed for {self.path}:"]
        lines.extend(f"  - {c.name}: {c.detail}" for c in self.failures)
        return "\n".join(lines)


def run_qa(
    path: Path | str,
    expected_width: int = 1080,
    expected_height: int = 1920,
    max_duration_seconds: float = 60.0,
    expect_audio: bool = True,
    frame_budget_seconds: float | None = 40.0,
    top_safe_pct: float = REQUIRED_TOP_SAFE_PCT,
    bottom_safe_pct: float = REQUIRED_BOTTOM_SAFE_PCT,
    right_safe_pct: float = REQUIRED_RIGHT_SAFE_PCT,
) -> QaReport:
    """Run technical + universal safe-zone geometry checks on a rendered file."""
    target = Path(path)
    report = QaReport(path=str(target))

    # Universal safe-zone geometry enforcement (Decision 5 Option A)
    safe_zone_ok = (
        top_safe_pct >= REQUIRED_TOP_SAFE_PCT
        and bottom_safe_pct >= REQUIRED_BOTTOM_SAFE_PCT
        and right_safe_pct >= REQUIRED_RIGHT_SAFE_PCT
    )
    report.add(
        "universal_safe_zone",
        safe_zone_ok,
        f"top={top_safe_pct:.0f}% (>={REQUIRED_TOP_SAFE_PCT:.0f}%), "
        f"bottom={bottom_safe_pct:.0f}% (>={REQUIRED_BOTTOM_SAFE_PCT:.0f}%), "
        f"right={right_safe_pct:.0f}% (>={REQUIRED_RIGHT_SAFE_PCT:.0f}%)",
    )

    if not target.is_file():
        report.add("file_exists", False, f"File not found: {target}")
        return report
    report.add("file_exists", True, "File present")

    size_bytes = target.stat().st_size
    if size_bytes == 0:
        report.add("non_empty", False, "File is zero bytes")
        return report
    report.add("non_empty", True, f"{size_bytes} bytes")

    try:
        info = probe_media(target)
    except MediaToolError as exc:
        report.add("probeable", False, str(exc))
        return report
    report.info = info
    report.add("probeable", True, info.describe())

    report.add(
        "has_video",
        info.has_video,
        f"video codec={info.video_codec or 'none'}",
    )

    report.add(
        "dimensions",
        (info.width, info.height) == (expected_width, expected_height),
        f"{info.width}x{info.height}, expected {expected_width}x{expected_height}",
    )

    aspect = info.width / info.height if info.height else 0.0
    expected_aspect = expected_width / expected_height
    report.add(
        "aspect_ratio",
        abs(aspect - expected_aspect) <= EXPECTED_ASPECT_TOLERANCE,
        f"aspect {aspect:.4f}, expected {expected_aspect:.4f}",
    )

    report.add(
        "duration",
        MIN_DURATION_SECONDS <= info.duration_seconds <= max_duration_seconds,
        f"{info.duration_seconds:.2f}s, allowed "
        f"{MIN_DURATION_SECONDS:.1f}s-{max_duration_seconds:.1f}s",
    )

    if frame_budget_seconds is not None:
        report.add(
            "source_excerpt_limit",
            info.duration_seconds <= frame_budget_seconds + 0.5,
            f"{info.duration_seconds:.2f}s against source-excerpt limit "
            f"{frame_budget_seconds:.0f}s (R2)",
        )

    if expect_audio:
        report.add(
            "audio_present",
            info.has_audio,
            f"audio codec={info.audio_codec or 'none'} (audio stream expected)",
        )
    else:
        report.add(
            "audio_muted",
            not info.has_audio,
            "no audio stream (R10 mute enforced)"
            if not info.has_audio
            else f"audio stream still present: {info.audio_codec}",
        )

    report.add(
        "even_dimensions",
        info.width % 2 == 0 and info.height % 2 == 0,
        f"{info.width}x{info.height} must be even for H.264",
    )

    return report


def run_dual_variant_qa(
    en_path: Path | str,
    ar_path: Path | str,
    **kwargs: object,
) -> tuple[QaReport, QaReport]:
    """Run QA checks on both ``<job_id>_en.mp4`` and ``<job_id>_ar.mp4``."""
    qa_en = run_qa(en_path, **kwargs)  # type: ignore[arg-type]
    qa_ar = run_qa(ar_path, **kwargs)  # type: ignore[arg-type]
    return qa_en, qa_ar
