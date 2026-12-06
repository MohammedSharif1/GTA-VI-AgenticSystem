"""Pluggable source file ingestion contract.

Abstracts how ``source_file`` arrives (files dropped into ``data/raw/``,
relative checkout paths, or custom source_resolver adapters) and automatically
records ``source_acquisition_method``, ``original_duration_seconds``, and
``source_sha256`` with paths stored relative to ``FIND_FEED_ROOT`` / ``MEDIA_ROOT``.
"""

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from src.ffmpeg_tools import MediaToolError, probe_media
from src.paths import raw_media_dir, resolve_media_path, to_relative_path


class IngestionError(RuntimeError):
    """Raised when a source resolver cannot locate or validate a media file."""


@dataclass(frozen=True)
class IngestionReceipt:
    """Provenance and integrity metadata recorded on source ingestion."""

    source_file_relative: str
    resolved_path: Path
    source_acquisition_method: str
    source_sha256: str
    original_duration_seconds: float | None

    def apply_to_job(self, job: dict[str, Any]) -> dict[str, Any]:
        """Populate ingestion provenance fields onto a job or candidate dict."""
        updated = dict(job)
        updated["source_file"] = self.source_file_relative
        updated["source_acquisition_method"] = self.source_acquisition_method
        updated["source_sha256"] = self.source_sha256
        if self.original_duration_seconds is not None:
            updated["original_duration_seconds"] = self.original_duration_seconds
        return updated


class SourceResolver(Protocol):
    """Pluggable adapter resolving a job/reference into a local readable file."""

    method_name: str

    def resolve(self, job: dict[str, Any]) -> Path | None: ...


class LocalDropResolver:
    """Resolves files dropped into ``data/raw/`` or referenced via relative paths."""

    method_name = "local_drop"

    def resolve(self, job: dict[str, Any]) -> Path | None:
        raw_ref = job.get("source_file")
        if raw_ref:
            candidate = resolve_media_path(str(raw_ref))
            if candidate and candidate.is_file():
                return candidate
            # Also check directly inside data/raw/ by filename
            by_name = raw_media_dir() / Path(str(raw_ref)).name
            if by_name.is_file():
                return by_name.resolve()

        # Fallback: check data/raw/<job_id>.mp4
        job_id = str(job.get("id") or job.get("candidate_id") or "").strip()
        if job_id:
            for ext in (".mp4", ".mov", ".mkv", ".webm"):
                drop_path = raw_media_dir() / f"{job_id}{ext}"
                if drop_path.is_file():
                    return drop_path.resolve()
        return None


def compute_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute SHA-256 hex digest of a local file without loading it into RAM."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


class IngestionRegistry:
    """Manages pluggable ``SourceResolver`` adapters."""

    def __init__(self, resolvers: list[SourceResolver] | None = None) -> None:
        self._resolvers: list[SourceResolver] = list(
            resolvers if resolvers is not None else [LocalDropResolver()]
        )

    def register(self, resolver: SourceResolver) -> None:
        self._resolvers.insert(0, resolver)

    def ingest(
        self,
        job: dict[str, Any],
        probe_duration: bool = True,
    ) -> IngestionReceipt | None:
        """Resolve ``source_file`` through configured adapters and compute metadata."""
        preferred_method = str(job.get("source_acquisition_method") or "").strip()
        ordered = sorted(
            self._resolvers,
            key=lambda r: 0 if r.method_name == preferred_method else 1,
        )

        resolved: Path | None = None
        used_method = preferred_method or "local_drop"

        for resolver in ordered:
            candidate = resolver.resolve(job)
            if candidate is not None and candidate.is_file():
                resolved = candidate
                used_method = preferred_method or resolver.method_name
                break

        if resolved is None:
            return None

        sha256 = compute_sha256(resolved)
        duration: float | None = None
        raw_dur = job.get("original_duration_seconds")
        if raw_dur is not None:
            try:
                duration = float(raw_dur)
            except (TypeError, ValueError):
                duration = None

        if duration is None and probe_duration:
            try:
                info = probe_media(resolved)
                duration = info.duration_seconds
            except MediaToolError:
                duration = None

        rel_path = to_relative_path(resolved) or str(resolved)
        return IngestionReceipt(
            source_file_relative=rel_path,
            resolved_path=resolved,
            source_acquisition_method=used_method,
            source_sha256=sha256,
            original_duration_seconds=duration,
        )
