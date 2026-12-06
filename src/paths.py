"""Repository-anchored filesystem paths and portable relative URI helpers.

Every tool resolves config, DB, log, media, and output locations relative to
``FIND_FEED_ROOT`` (and ``MEDIA_ROOT`` for media assets), so repositories and
job records stay 100% portable across machines.
"""

import os
from pathlib import Path

ROOT_ENV_VAR = "FIND_FEED_ROOT"
MEDIA_ROOT_ENV_VAR = "MEDIA_ROOT"
DB_PATH_ENV_VAR = "DB_PATH"


def project_root() -> Path:
    """Absolute path to the repository root."""
    override = os.getenv(ROOT_ENV_VAR)
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parents[1]


def media_root() -> Path:
    """Base root for media assets (defaults to ``project_root()``)."""
    override = os.getenv(MEDIA_ROOT_ENV_VAR)
    if override:
        return Path(override).expanduser().resolve()
    return project_root()


def config_dir() -> Path:
    return project_root() / "config"


def config_path(filename: str) -> Path:
    return config_dir() / filename


def logs_dir() -> Path:
    return project_root() / "logs"


def candidates_dir() -> Path:
    return logs_dir() / "candidates"


def runs_log_path() -> Path:
    return logs_dir() / "runs.jsonl"


def out_dir() -> Path:
    return project_root() / "out"


def data_dir() -> Path:
    return project_root() / "data"


def raw_media_dir() -> Path:
    return data_dir() / "raw"


def separated_media_dir() -> Path:
    return data_dir() / "separated"


def db_path() -> Path:
    """Canonical SQLite database path (``data/find_feed.db`` by default)."""
    override = os.getenv(DB_PATH_ENV_VAR)
    if override:
        p = Path(override).expanduser()
        return p if p.is_absolute() else (project_root() / p).resolve()
    return data_dir() / "find_feed.db"


def jobs_dir() -> Path:
    return project_root() / "jobs"


def ensure_parent(path: Path) -> Path:
    """Create the parent directory of ``path`` if needed and return ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def is_external_uri(value: str | None) -> bool:
    """True if value is a web URI rather than a local filesystem path."""
    if not value:
        return False
    lowered = value.strip().lower()
    return lowered.startswith(("http://", "https://", "s3://", "gs://"))


def to_relative_path(path: Path | str | None, base: Path | None = None) -> str | None:
    """Convert a local filesystem path to a portable POSIX relative path.

    Web URIs (``https://...``) are preserved untouched. Paths under
    ``MEDIA_ROOT`` or ``FIND_FEED_ROOT`` become clean POSIX relative strings
    such as ``data/raw/clip.mp4`` or ``out/job-1/job-1_en.mp4``.
    """
    if path is None:
        return None
    raw = str(path).strip()
    if not raw:
        return None
    if is_external_uri(raw):
        return raw

    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        return candidate.as_posix()

    resolved = candidate.resolve()
    bases = [b for b in (base, media_root(), project_root()) if b is not None]
    for root in bases:
        try:
            return resolved.relative_to(root.resolve()).as_posix()
        except ValueError:
            continue

    # Outside known roots: return POSIX representation cleanly
    return resolved.as_posix()


def resolve_media_path(path_or_rel: Path | str | None) -> Path | None:
    """Resolve a relative asset path against ``MEDIA_ROOT`` or ``FIND_FEED_ROOT``."""
    if path_or_rel is None:
        return None
    raw = str(path_or_rel).strip()
    if not raw or is_external_uri(raw):
        return None

    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        return candidate

    under_media = (media_root() / candidate).resolve()
    if under_media.exists():
        return under_media
    return (project_root() / candidate).resolve()
