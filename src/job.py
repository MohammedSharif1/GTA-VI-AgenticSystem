"""Job schema: loading, normalisation, and intake-to-render handoff.

Supports:
- Source polymorphism (``source_type``: ``operator_original``, ``official_rockstar``, ``creator_clip``)
- Non-blocking creator permission metadata (``human_approved``, ``permission_proof_uri``)
- All 5 canonical categories + editorial overlay fields (``hook_text_en``,
  ``hook_text_ar``, ``context_line``, ``closing_line``, ``labels``)
- Structured ``evidence`` list, ``game_version``, ``patch_tag``, ``topic_key``,
  and canonical ``source_url``
- Relative asset paths anchored to ``FIND_FEED_ROOT`` / ``MEDIA_ROOT``
- Hard-locked ``commercial_use = False`` under Option A
"""

from pathlib import Path
from typing import Any

import yaml

from src.dedup import (
    canonicalize_source_url,
    normalize_evidence_list,
    normalize_topic_key,
)
from src.paths import jobs_dir, to_relative_path
from src.policy import resolve_category

DEFAULT_PLATFORMS = (
    "youtube_shorts",
    "tiktok",
    "instagram_reels",
    "snapchat_spotlight",
)

# Fields copied straight from an intake result into a job.
PASSTHROUGH_FIELDS = (
    "source_type",
    "source_url",
    "source_acquisition_method",
    "original_duration_seconds",
    "source_sha256",
    "creator_name",
    "creator_channel_url",
    "topic_summary",
    "topic_key",
    "category",
    "series",
    "sensitivity",
    "start_time",
    "end_time",
    "cutscene_seconds",
    "hook_text_en",
    "hook_text_ar",
    "hook_text",
    "context_line",
    "closing_line",
    "labels",
    "claim_text",
    "evidence",
    "evidence_link",
    "game_version",
    "patch_tag",
    "language_spoken",
    "has_creator_speech",
    "use_ai_voiceover",
    "tts_voice",
    "clean_ambient_windows",
    "clean_ambient_file",
    "human_approved",
    "permission_proof_uri",
    "commercial_use",
    "x_offset_ratio",
    "notes",
)


class JobError(ValueError):
    """Raised when a job file is missing, unreadable, or not a mapping."""


def load_job(path: Path | str) -> dict[str, Any]:
    """Load and normalise a job YAML file."""
    job_path = Path(path)
    if not job_path.is_file():
        raise JobError(f"Job file not found: {job_path}")
    with open(job_path, "r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    if not isinstance(raw, dict):
        raise JobError(f"Job file {job_path} must contain a YAML mapping.")
    job = normalise_job(raw)
    job.setdefault("_job_path", str(job_path))
    return job


def normalise_job(raw: dict[str, Any]) -> dict[str, Any]:
    """Coerce a raw job mapping into the canonical shape."""
    job: dict[str, Any] = dict(raw)

    # Source type polymorphism (default creator_clip for backward compatibility)
    if not job.get("source_type"):
        job["source_type"] = "creator_clip"
    else:
        job["source_type"] = str(job["source_type"]).strip()

    if job["source_type"] == "official_rockstar" and not job.get("creator_name"):
        job["creator_name"] = "Rockstar Games"
    elif job["source_type"] == "operator_original" and not job.get("creator_name"):
        job["creator_name"] = "The Find Feed"

    # Category / series alias alignment across the 5 VALID_CATEGORIES
    resolved_cat = resolve_category(job.get("category") or job.get("series"))
    if resolved_cat:
        job["category"] = resolved_cat
        job["series"] = resolved_cat

    # Hook banner passthrough (legacy hook_text -> hook_text_en)
    if not job.get("hook_text_en") and job.get("hook_text"):
        job["hook_text_en"] = str(job["hook_text"]).strip()

    labels = job.get("labels") or []
    if isinstance(labels, str):
        labels = [l.strip() for l in labels.split(",") if l.strip()]
    job["labels"] = list(labels)

    # Accept all music-field spellings
    music_flag = bool(
        job.get("licensed_music_audible")
        or job.get("has_licensed_music")
        or job.get("licensed_music_present")
        or False
    )
    job["licensed_music_audible"] = music_flag
    job["has_licensed_music"] = music_flag

    job.setdefault("has_creator_speech", True)
    job["has_creator_speech"] = bool(job["has_creator_speech"])
    job.setdefault("use_ai_voiceover", False)
    job["use_ai_voiceover"] = bool(job["use_ai_voiceover"])

    # Permission & Option A non-commercial posture
    job.setdefault("human_approved", False)
    job["human_approved"] = bool(job["human_approved"])
    job.setdefault("commercial_use", False)
    job["commercial_use"] = bool(job["commercial_use"])

    # Normalize paths relative to FIND_FEED_ROOT / MEDIA_ROOT
    if job.get("source_file"):
        job["source_file"] = to_relative_path(str(job["source_file"]))
    if job.get("permission_proof_uri"):
        job["permission_proof_uri"] = to_relative_path(str(job["permission_proof_uri"]))

    # Structured evidence normalization (preserving evidence_link compatibility)
    job["evidence"] = normalize_evidence_list(job)

    # Canonical dedup keys
    if job.get("source_url") and not job.get("canonical_source_url"):
        job["canonical_source_url"] = canonicalize_source_url(str(job["source_url"]))
    if job.get("topic_summary") and not job.get("topic_key"):
        job["topic_key"] = normalize_topic_key(str(job["topic_summary"]))

    flags = job.get("content_flags") or []
    if isinstance(flags, str):
        flags = [flags]
    job["content_flags"] = list(flags)

    if job.get("platforms"):
        job["platforms"] = [str(p) for p in job["platforms"]]
    else:
        job.setdefault("platforms", list(DEFAULT_PLATFORMS))

    for field_name in ("start_time", "end_time", "cutscene_seconds", "original_duration_seconds"):
        value = job.get(field_name)
        if value is not None and value != "":
            try:
                job[field_name] = float(value)
            except (TypeError, ValueError):
                pass

    job.setdefault("id", _default_job_id())
    return job


def _default_job_id() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("job-%Y%m%d-%H%M%S")


def job_from_candidate(
    candidate: dict[str, Any],
    source_file: str | None = None,
    job_id: str | None = None,
) -> dict[str, Any]:
    """Build a render job from a triaged intake candidate.

    Passes through editorial fields (``hook_text_en``, ``hook_text_ar``,
    ``context_line``, ``closing_line``, ``labels``), structured ``evidence``,
    ``source_type``, and permission state. Nothing here grants publish clearance.
    """
    job: dict[str, Any] = {}

    for field_name in PASSTHROUGH_FIELDS:
        if field_name in candidate and candidate[field_name] is not None:
            job[field_name] = candidate[field_name]

    job["id"] = job_id or candidate.get("candidate_id") or _default_job_id()
    if source_file:
        job["source_file"] = to_relative_path(source_file)
    elif candidate.get("source_file"):
        job["source_file"] = to_relative_path(str(candidate["source_file"]))

    music = bool(
        candidate.get("licensed_music_audible")
        or candidate.get("has_licensed_music")
        or candidate.get("licensed_music_present")
        or False
    )
    job["licensed_music_audible"] = music
    job["has_licensed_music"] = music

    flags = candidate.get("content_flags") or []
    if isinstance(flags, str):
        flags = [flags]
    job["content_flags"] = list(flags)

    job["platforms"] = list(candidate.get("platforms") or DEFAULT_PLATFORMS)
    job["publish_clearance"] = False

    return normalise_job(job)


def write_job(job: dict[str, Any], path: Path | str) -> Path:
    """Write a job to YAML, stripping internal keys."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {k: v for k, v in job.items() if not str(k).startswith("_")}
    with open(target, "w", encoding="utf-8") as handle:
        yaml.safe_dump(payload, handle, sort_keys=False, allow_unicode=True)
    return target


def default_job_path(job_id: str) -> Path:
    return jobs_dir() / f"{job_id}.yaml"
