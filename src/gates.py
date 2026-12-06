"""Deterministic gates enforcing rights, source polymorphism, and R1-R10 rules.

Design notes
------------
* Source polymorphism (``source_type``):
  - ``operator_original``: bypasses third-party creator permission & opt-out checks.
  - ``official_rockstar``: bypasses creator permission & opt-out checks; applies Rockstar attribution.
  - ``creator_clip``: non-blocking during rendering/QA (missing proof or pending
    ``human_approved`` logs a warning and keeps ``publish_clearance = False``),
    and strictly enforced by ``validate_publish_gates()`` before public posting.
* Non-commercial posture (Option A): ``commercial_use = True`` is hard-blocked
  unless config explicitly records legal clearance.
* Take-Two outreach suppression: ``take2_outreach_required = False`` in policy
  ensures emailing Take-Two is never treated as a blocker.
* Structured evidence: claims require at least one evidence entry with a URL
  (supporting both ``evidence: [{id, url, ...}]`` and legacy ``evidence_link``).
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.dedup import normalize_evidence_list
from src.optout import find_opt_out_match, load_opt_out_list
from src.paths import resolve_media_path
from src.policy import (
    BLOCKED_SENSITIVITY,
    SENSITIVITY_LEVELS,
    VALID_CATEGORIES,
    VALID_SOURCE_TYPES,
    Policy,
    PolicyError,
    load_policy,
    resolve_category,
)

BASE_REQUIRED_FIELDS = ("id", "start_time", "end_time", "sensitivity")
MUSIC_FIELDS = ("licensed_music_audible", "has_licensed_music", "licensed_music_present")
CONTENT_FLAGS_FIELD = "content_flags"


class GateValidationError(Exception):
    """Raised when a job fails one or more deterministic policy checks."""

    def __init__(self, failures: list[str]) -> None:
        self.failures = list(failures)
        super().__init__(" ".join(self.failures))


@dataclass
class GateReport:
    """Outcome of a successful gate evaluation."""

    passed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def add(self, name: str) -> None:
        self.passed.append(name)

    def warn(self, message: str) -> None:
        self.warnings.append(message)


def is_music_audible(job: dict[str, Any]) -> bool:
    """True if the job declares audible licensed or radio music."""
    for name in MUSIC_FIELDS:
        if name in job and job[name] is not None:
            return bool(job[name])
    return False


def _coerce_seconds(value: Any, field_name: str, failures: list[str]) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        failures.append(f"{field_name} must be a number of seconds, got {value!r}.")
        return None


def _resolve_source_type(job: dict[str, Any], failures: list[str]) -> str:
    raw = job.get("source_type")
    if raw is None or raw == "":
        return "creator_clip"
    val = str(raw).strip()
    if val not in VALID_SOURCE_TYPES:
        failures.append(
            f"Unknown source_type {val!r}. Expected one of: {', '.join(VALID_SOURCE_TYPES)}."
        )
        return val
    return val


def _check_required_fields(
    job: dict[str, Any], source_type: str, failures: list[str]
) -> None:
    required = list(BASE_REQUIRED_FIELDS)
    if source_type == "creator_clip":
        required.extend(["source_url", "creator_name"])
    elif source_type == "official_rockstar":
        required.append("source_url")
    # operator_original may omit source_url and creator_name

    for name in required:
        value = job.get(name)
        if value is None or value == "":
            failures.append(f"Missing required field: {name}.")


def _check_timing(
    job: dict[str, Any], failures: list[str], max_seconds: float
) -> tuple[float, float] | None:
    start = _coerce_seconds(job.get("start_time"), "start_time", failures)
    end = _coerce_seconds(job.get("end_time"), "end_time", failures)
    if start is None or end is None:
        return None
    if start < 0:
        failures.append(f"start_time must not be negative, got {start:.2f}s.")
        return None
    duration = end - start
    if duration <= 0:
        failures.append(
            f"Invalid excerpt window: end_time {end:.2f}s must be after "
            f"start_time {start:.2f}s."
        )
        return None
    if duration > max_seconds:
        failures.append(
            f"Excerpt duration {duration:.1f}s exceeds the {max_seconds:.0f}s "
            "source-excerpt limit (R2)."
        )
        return None
    return start, end


def _check_cutscene_ratio(
    job: dict[str, Any],
    excerpt_seconds: float | None,
    failures: list[str],
    max_ratio: float,
) -> None:
    raw = job.get("cutscene_seconds")
    if raw in (None, "", 0, 0.0):
        return
    cutscene = _coerce_seconds(raw, "cutscene_seconds", failures)
    if cutscene is None:
        return
    if cutscene < 0:
        failures.append(f"cutscene_seconds must not be negative, got {cutscene}.")
        return
    if excerpt_seconds is None or excerpt_seconds <= 0:
        return
    ratio = cutscene / excerpt_seconds
    if ratio > max_ratio:
        failures.append(
            f"Cutscene content is {ratio:.1%} of the excerpt, above the "
            f"{max_ratio:.0%} limit (R9)."
        )


def _check_sensitivity(job: dict[str, Any], failures: list[str]) -> None:
    sensitivity = job.get("sensitivity")
    if sensitivity is None or sensitivity == "":
        return
    if sensitivity == BLOCKED_SENSITIVITY:
        failures.append(
            f"Sensitivity {BLOCKED_SENSITIVITY!r} content is not published in the "
            "current phase."
        )
        return
    if sensitivity not in SENSITIVITY_LEVELS:
        failures.append(
            f"Unknown sensitivity {sensitivity!r}. "
            f"Expected one of: {', '.join(SENSITIVITY_LEVELS)}."
        )


def _check_category(job: dict[str, Any], failures: list[str]) -> None:
    raw_cat = job.get("category") or job.get("series")
    if raw_cat is None or raw_cat == "":
        return
    category = resolve_category(str(raw_cat))
    if category not in VALID_CATEGORIES:
        failures.append(
            f"Unknown category {raw_cat!r}. "
            f"Expected one of: {', '.join(VALID_CATEGORIES)}."
        )


def _check_content_flags(
    job: dict[str, Any], failures: list[str], hard_blocked: tuple[str, ...]
) -> None:
    flags = job.get(CONTENT_FLAGS_FIELD) or []
    if isinstance(flags, str):
        flags = [flags]
    if not isinstance(flags, list):
        failures.append(
            f"{CONTENT_FLAGS_FIELD} must be a list of content traits, "
            f"got {type(flags).__name__}."
        )
        return
    for flag in flags:
        if flag in hard_blocked:
            failures.append(
                f"Content trait {flag!r} is hard-blocked "
                "(R9, config/blocked_content.yaml)."
            )


def _check_claim_evidence(job: dict[str, Any], failures: list[str]) -> None:
    claim = str(job.get("claim_text") or "").strip()
    if not claim:
        return
    evidence_items = normalize_evidence_list(job)
    has_valid_url = any(bool(item.get("url")) for item in evidence_items)
    if not has_valid_url:
        failures.append(
            "A factual claim is present without evidence (R8). "
            "Attach at least one evidence item with a URL or evidence_link."
        )


def _check_creator_opt_out(
    job: dict[str, Any], source_type: str, failures: list[str]
) -> None:
    if source_type in ("operator_original", "official_rockstar"):
        return
    entries = load_opt_out_list()
    match = find_opt_out_match(
        job.get("creator_name"),
        job.get("creator_channel_url"),
        entries,
    )
    if match:
        failures.append(match.describe())


def _check_commercial_use(
    job: dict[str, Any], policy: Policy, failures: list[str]
) -> None:
    if bool(job.get("commercial_use", False)) and not policy.governance.commercial_use:
        failures.append(
            "commercial_use=True is blocked under Option A non-commercial posture "
            "until explicit legal clearance is recorded in config."
        )


def _check_permission_non_blocking(
    job: dict[str, Any], source_type: str, report: GateReport
) -> None:
    """Decision 1: pending creator permission logs warnings, NEVER blocks rendering."""
    if source_type == "operator_original":
        report.add("source_type_operator_original_clear")
        return
    if source_type == "official_rockstar":
        report.add("source_type_official_rockstar_clear")
        return

    proof = str(job.get("permission_proof_uri") or "").strip()
    human_approved = bool(job.get("human_approved", False))

    if not proof:
        report.warn(
            "No permission_proof_uri attached for creator_clip; render/QA proceeds "
            "with publish_clearance=False."
        )
    if not human_approved:
        report.warn(
            "creator_clip is awaiting human_approved=True before publishing; "
            "editing, voiceover, subtitles, and QA are allowed to proceed."
        )
    else:
        report.add("creator_permission_approved")


def _check_platforms(
    job: dict[str, Any],
    report: GateReport,
    failures: list[str],
    known: list[str],
) -> None:
    platforms = job.get("platforms")
    if platforms is None:
        report.warn(
            "No target platforms declared; QA will use the universal master geometry."
        )
        return
    if not isinstance(platforms, list) or not platforms:
        failures.append("platforms must be a non-empty list when provided.")
        return
    unknown = [p for p in platforms if p not in known]
    if unknown:
        failures.append(
            f"Unknown target platform(s): {', '.join(map(str, unknown))}. "
            f"Known: {', '.join(known)}."
        )


def validate_hook_gates(job: dict[str, Any]) -> None:
    """Enforce mandatory bilingual opening hook banner (Decision 6)."""
    failures: list[str] = []
    if not str(job.get("hook_text_en") or job.get("hook_text") or "").strip():
        failures.append("Missing required bilingual hook banner: hook_text_en.")
    if not str(job.get("hook_text_ar") or "").strip():
        failures.append("Missing required bilingual hook banner: hook_text_ar.")
    if failures:
        raise GateValidationError(failures)


def collect_gate_failures(
    job: dict[str, Any],
    require_hooks: bool = False,
) -> tuple[list[str], GateReport]:
    """Evaluate every pre-render deterministic gate and return failures + report."""
    report = GateReport()
    failures: list[str] = []

    try:
        policy = load_policy()
    except PolicyError as exc:
        raise GateValidationError([f"Policy configuration unusable: {exc}"]) from exc

    source_type = _resolve_source_type(job, failures)
    _check_required_fields(job, source_type, failures)
    _check_sensitivity(job, failures)
    _check_category(job, failures)
    _check_content_flags(job, failures, policy.hard_blocked_traits)
    _check_claim_evidence(job, failures)
    _check_creator_opt_out(job, source_type, failures)
    _check_commercial_use(job, policy, failures)
    _check_platforms(job, report, failures, policy.platform_names())

    timing = _check_timing(job, failures, policy.limits.max_excerpt_seconds)
    excerpt_seconds = (timing[1] - timing[0]) if timing else None
    _check_cutscene_ratio(
        job, excerpt_seconds, failures, policy.limits.max_cutscene_ratio
    )

    if require_hooks:
        try:
            validate_hook_gates(job)
        except GateValidationError as exc:
            failures.extend(exc.failures)
    else:
        has_en = bool(str(job.get("hook_text_en") or job.get("hook_text") or "").strip())
        has_ar = bool(str(job.get("hook_text_ar") or "").strip())
        if not (has_en and has_ar):
            report.warn(
                "Bilingual hook banner incomplete; hook_agent will generate "
                "hook_text_en and hook_text_ar before rendering."
            )

    _check_permission_non_blocking(job, source_type, report)

    if is_music_audible(job):
        has_speech = bool(job.get("has_creator_speech", True))
        if has_speech:
            report.warn(
                "Licensed/radio music overlaps creator speech: pipeline will attempt "
                "local stem separation (demucs/htdemucs) or mute + edge-tts fallback (R10)."
            )
        else:
            report.warn(
                "Licensed or radio music is audible: source audio will be muted (R10)."
            )

    source_file = job.get("source_file")
    if not source_file:
        report.warn(
            "No source_file declared. Gates pass, but rendering stops until "
            "resolved via data/raw/ or a source_resolver adapter."
        )
    else:
        resolved = resolve_media_path(str(source_file))
        if not resolved or not resolved.is_file():
            report.warn(
                f"source_file {source_file!r} is not present locally yet."
            )

    if not failures:
        report.add("source_type_valid")
        report.add("required_fields_present")
        report.add("sensitivity_approved")
        report.add("category_valid")
        report.add("content_traits_allowed")
        report.add("claim_evidence_aligned")
        report.add("creator_opt_out_clear")
        report.add("non_commercial_locked")
        report.add("platforms_known")
        report.add("duration_within_limit")
        report.add("cutscene_ratio_valid")

    return failures, report


def validate_job_gates(
    job: dict[str, Any], require_hooks: bool = False
) -> GateReport:
    """Validate a job dict against every pre-render deterministic gate."""
    if not isinstance(job, dict):
        raise GateValidationError(
            [f"Job must be a mapping, got {type(job).__name__}."]
        )
    failures, report = collect_gate_failures(job, require_hooks=require_hooks)
    if failures:
        raise GateValidationError(failures)
    return report


def validate_publish_gates(job: dict[str, Any]) -> GateReport:
    """Strict publishing gate — enforced ONLY when publishing externally.

    Unlike rendering (which is non-blocking for pending creator permission),
    public publishing strictly requires:
    - All policy & hook gates passing
    - ``qa_passed == True``
    - ``commercial_use == False`` (unless config permits)
    - For ``creator_clip``: ``human_approved == True``
    """
    report = validate_job_gates(job, require_hooks=True)
    failures: list[str] = []

    source_type = str(job.get("source_type") or "creator_clip")
    if source_type == "creator_clip" and not bool(job.get("human_approved", False)):
        failures.append(
            "creator_clip requires human_approved=True before public posting "
            "(permission cannot be bypassed)."
        )

    if not bool(job.get("qa_passed", False)):
        failures.append("Cannot publish before QA passes (qa_passed=True).")

    if failures:
        raise GateValidationError(failures)

    report.add("publish_clearance_verified")
    return report
