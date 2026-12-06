"""Canonical SQLite state store and repository interface (``data/find_feed.db``).

Tracks every candidate's full lifecycle across a deterministic state machine:
    triaged -> permission_pending -> rendered -> qa_passed -> approved -> published -> taken_down
(alongside ``needs_review``, ``blocked``, and ``qa_failed`` states).

All file paths (``source_file``, ``output_en``, ``output_ar``, local
``permission_proof_uri``) are normalized as POSIX paths relative to
``FIND_FEED_ROOT`` / ``MEDIA_ROOT`` for full portability.

Designed behind ``CandidateRepository`` so migrating to PostgreSQL/Supabase or
exporting to Google Sheets requires zero changes to business logic.
"""

import csv
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from src.dedup import (
    canonicalize_source_url,
    normalize_evidence_list,
    normalize_topic_key,
)
from src.paths import db_path, ensure_parent, to_relative_path

LIFECYCLE_STATES: tuple[str, ...] = (
    "triaged",
    "needs_review",
    "blocked",
    "permission_pending",
    "rendered",
    "qa_passed",
    "qa_failed",
    "approved",
    "published",
    "taken_down",
)

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "triaged": {"permission_pending", "rendered", "needs_review", "blocked"},
    "needs_review": {"triaged", "permission_pending", "rendered", "blocked"},
    "blocked": {"triaged", "taken_down"},
    "permission_pending": {"rendered", "approved", "blocked", "taken_down"},
    "rendered": {"qa_passed", "qa_failed", "permission_pending", "taken_down"},
    "qa_failed": {"rendered", "blocked", "taken_down"},
    "qa_passed": {"approved", "permission_pending", "taken_down"},
    "approved": {"published", "taken_down"},
    "published": {"taken_down"},
    "taken_down": set(),
}


class LifecycleError(ValueError):
    """Raised when a forbidden state transition or clearance violation occurs."""


class CandidateRepository(Protocol):
    """Abstract repository interface for SQLite / future PostgreSQL backends."""

    def save_candidate(self, record: dict[str, Any]) -> str: ...
    def get_candidate(self, candidate_id: str) -> dict[str, Any] | None: ...
    def list_candidates(
        self, status: str | None = None, since_days: int | None = None
    ) -> list[dict[str, Any]]: ...
    def find_by_canonical_url(self, source_url: str) -> list[dict[str, Any]]: ...
    def find_by_topic_key(
        self, topic_key: str, window_days: int = 7
    ) -> list[dict[str, Any]]: ...
    def transition_status(
        self, candidate_id: str, new_status: str, actor: str = "system", note: str = ""
    ) -> dict[str, Any]: ...
    def record_permission(
        self,
        candidate_id: str,
        human_approved: bool,
        proof_uri: str | None = None,
        actor: str = "operator",
    ) -> dict[str, Any]: ...
    def record_render_outputs(
        self,
        candidate_id: str,
        output_en: str | None,
        output_ar: str | None,
        audio_strategy: str,
        qa_passed: bool,
    ) -> dict[str, Any]: ...
    def record_publication(
        self,
        candidate_id: str,
        platform: str,
        variant_lang: str,
        post_url: str,
        actor: str = "operator",
    ) -> None: ...
    def record_takedown(
        self, candidate_id: str, reason: str, actor: str = "operator"
    ) -> dict[str, Any]: ...
    def flag_outdated_guides(self, current_patch_tag: str) -> list[str]: ...
    def export_sheet_csv(self, output_path: Path | str) -> Path: ...


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS candidates (
    candidate_id TEXT PRIMARY KEY,
    source_type TEXT NOT NULL DEFAULT 'creator_clip',
    source_url TEXT NOT NULL,
    canonical_source_url TEXT NOT NULL,
    creator_name TEXT NOT NULL DEFAULT '',
    creator_channel_url TEXT,
    topic_summary TEXT NOT NULL DEFAULT '',
    topic_key TEXT NOT NULL DEFAULT '',
    category TEXT,
    sensitivity TEXT,
    game_version TEXT,
    patch_tag TEXT,
    stale_after_patch INTEGER NOT NULL DEFAULT 0,
    language_spoken TEXT,
    has_creator_speech INTEGER NOT NULL DEFAULT 1,
    has_licensed_music INTEGER NOT NULL DEFAULT 0,
    use_ai_voiceover INTEGER NOT NULL DEFAULT 0,
    cutscene_seconds REAL NOT NULL DEFAULT 0.0,
    start_time REAL,
    end_time REAL,
    original_duration_seconds REAL,
    source_acquisition_method TEXT,
    source_sha256 TEXT,
    source_file TEXT,
    hook_text_en TEXT,
    hook_text_ar TEXT,
    context_line TEXT,
    closing_line TEXT,
    labels_json TEXT NOT NULL DEFAULT '[]',
    claim_text TEXT,
    content_flags_json TEXT NOT NULL DEFAULT '[]',
    platforms_json TEXT NOT NULL DEFAULT '[]',
    human_approved INTEGER NOT NULL DEFAULT 0,
    permission_proof_uri TEXT,
    commercial_use INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'triaged',
    publish_clearance INTEGER NOT NULL DEFAULT 0,
    qa_passed INTEGER NOT NULL DEFAULT 0,
    audio_strategy TEXT,
    output_en TEXT,
    output_ar TEXT,
    flags_json TEXT NOT NULL DEFAULT '[]',
    gate_results_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_candidates_canonical_url
    ON candidates (canonical_source_url);
CREATE INDEX IF NOT EXISTS idx_candidates_topic_key
    ON candidates (topic_key);
CREATE INDEX IF NOT EXISTS idx_candidates_status
    ON candidates (status);

CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id TEXT NOT NULL,
    evidence_id TEXT NOT NULL,
    url TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    game_version TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (candidate_id) REFERENCES candidates(candidate_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT NOT NULL,
    actor TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (candidate_id) REFERENCES candidates(candidate_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    variant_lang TEXT NOT NULL,
    post_url TEXT NOT NULL,
    published_at TEXT NOT NULL,
    removed_at TEXT,
    FOREIGN KEY (candidate_id) REFERENCES candidates(candidate_id) ON DELETE CASCADE
);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SqliteCandidateRepository:
    """SQLite canonical implementation of ``CandidateRepository``."""

    def __init__(self, database_path: Path | str | None = None) -> None:
        self.db_file = Path(database_path) if database_path else db_path()
        ensure_parent(self.db_file)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    def _row_to_dict(
        self, conn: sqlite3.Connection, row: sqlite3.Row
    ) -> dict[str, Any]:
        data = dict(row)
        data["stale_after_patch"] = bool(data["stale_after_patch"])
        data["has_creator_speech"] = bool(data["has_creator_speech"])
        data["has_licensed_music"] = bool(data["has_licensed_music"])
        data["use_ai_voiceover"] = bool(data["use_ai_voiceover"])
        data["human_approved"] = bool(data["human_approved"])
        data["commercial_use"] = bool(data["commercial_use"])
        data["publish_clearance"] = bool(data["publish_clearance"])
        data["qa_passed"] = bool(data["qa_passed"])
        data["labels"] = json.loads(data.pop("labels_json", "[]"))
        data["content_flags"] = json.loads(data.pop("content_flags_json", "[]"))
        data["platforms"] = json.loads(data.pop("platforms_json", "[]"))
        data["flags"] = json.loads(data.pop("flags_json", "[]"))
        data["gate_results"] = json.loads(data.pop("gate_results_json", "{}"))

        ev_rows = conn.execute(
            "SELECT evidence_id AS id, url, note, game_version "
            "FROM evidence WHERE candidate_id = ? ORDER BY id ASC",
            (data["candidate_id"],),
        ).fetchall()
        data["evidence"] = [dict(r) for r in ev_rows]

        pub_rows = conn.execute(
            "SELECT platform, variant_lang, post_url, published_at, removed_at "
            "FROM publications WHERE candidate_id = ? ORDER BY id ASC",
            (data["candidate_id"],),
        ).fetchall()
        data["publications"] = [dict(r) for r in pub_rows]
        return data

    def save_candidate(self, record: dict[str, Any]) -> str:
        """Insert or update a candidate record, normalizing paths and evidence."""
        payload = record.get("input") if isinstance(record.get("input"), dict) else record
        candidate_id = str(
            record.get("candidate_id") or payload.get("id") or ""
        ).strip()
        if not candidate_id:
            raise ValueError("Candidate record must include 'candidate_id' or 'id'.")

        now = _now_iso()
        source_url = str(payload.get("source_url") or "")
        canonical_url = canonicalize_source_url(source_url)
        topic_summary = str(payload.get("topic_summary") or "")
        topic_key = str(
            payload.get("topic_key") or normalize_topic_key(topic_summary)
        )
        source_type = str(payload.get("source_type") or "creator_clip")

        raw_status = str(record.get("status") or "triaged")
        if raw_status == "accepted":
            status = (
                "permission_pending"
                if source_type == "creator_clip" and not payload.get("human_approved")
                else "triaged"
            )
        elif raw_status in LIFECYCLE_STATES:
            status = raw_status
        else:
            status = "triaged"

        # Option A hard lock: commercial_use is strictly False
        if bool(payload.get("commercial_use", False)):
            raise LifecycleError(
                "commercial_use=True is blocked under Option A non-commercial posture."
            )

        music_audible = bool(
            payload.get("licensed_music_audible")
            or payload.get("has_licensed_music")
            or payload.get("licensed_music_present")
            or False
        )
        human_approved = bool(payload.get("human_approved", False))
        # Never accept publish_clearance=True at intake
        publish_clearance = False

        evidence_items = normalize_evidence_list(payload)
        created_at = str(record.get("timestamp") or now)

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT status, created_at FROM candidates WHERE candidate_id = ?",
                (candidate_id,),
            ).fetchone()
            if existing:
                created_at = existing["created_at"]

            conn.execute(
                """
                INSERT INTO candidates (
                    candidate_id, source_type, source_url, canonical_source_url,
                    creator_name, creator_channel_url, topic_summary, topic_key,
                    category, sensitivity, game_version, patch_tag,
                    stale_after_patch, language_spoken, has_creator_speech,
                    has_licensed_music, use_ai_voiceover, cutscene_seconds,
                    start_time, end_time, original_duration_seconds,
                    source_acquisition_method, source_sha256, source_file,
                    hook_text_en, hook_text_ar, context_line, closing_line,
                    labels_json, claim_text, content_flags_json, platforms_json,
                    human_approved, permission_proof_uri, commercial_use,
                    status, publish_clearance, qa_passed, audio_strategy,
                    output_en, output_ar, flags_json, gate_results_json,
                    created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                ON CONFLICT(candidate_id) DO UPDATE SET
                    source_type=excluded.source_type,
                    source_url=excluded.source_url,
                    canonical_source_url=excluded.canonical_source_url,
                    creator_name=excluded.creator_name,
                    creator_channel_url=excluded.creator_channel_url,
                    topic_summary=excluded.topic_summary,
                    topic_key=excluded.topic_key,
                    category=excluded.category,
                    sensitivity=excluded.sensitivity,
                    game_version=excluded.game_version,
                    patch_tag=excluded.patch_tag,
                    language_spoken=excluded.language_spoken,
                    has_creator_speech=excluded.has_creator_speech,
                    has_licensed_music=excluded.has_licensed_music,
                    use_ai_voiceover=excluded.use_ai_voiceover,
                    cutscene_seconds=excluded.cutscene_seconds,
                    start_time=excluded.start_time,
                    end_time=excluded.end_time,
                    original_duration_seconds=excluded.original_duration_seconds,
                    source_acquisition_method=excluded.source_acquisition_method,
                    source_sha256=excluded.source_sha256,
                    source_file=excluded.source_file,
                    hook_text_en=excluded.hook_text_en,
                    hook_text_ar=excluded.hook_text_ar,
                    context_line=excluded.context_line,
                    closing_line=excluded.closing_line,
                    labels_json=excluded.labels_json,
                    claim_text=excluded.claim_text,
                    content_flags_json=excluded.content_flags_json,
                    platforms_json=excluded.platforms_json,
                    human_approved=excluded.human_approved,
                    permission_proof_uri=excluded.permission_proof_uri,
                    status=excluded.status,
                    flags_json=excluded.flags_json,
                    gate_results_json=excluded.gate_results_json,
                    updated_at=excluded.updated_at
                """,
                (
                    candidate_id,
                    source_type,
                    source_url,
                    canonical_url,
                    str(payload.get("creator_name") or ""),
                    payload.get("creator_channel_url"),
                    topic_summary,
                    topic_key,
                    payload.get("category"),
                    payload.get("sensitivity"),
                    payload.get("game_version"),
                    payload.get("patch_tag"),
                    int(bool(payload.get("stale_after_patch", False))),
                    payload.get("language_spoken"),
                    int(bool(payload.get("has_creator_speech", True))),
                    int(music_audible),
                    int(bool(payload.get("use_ai_voiceover", False))),
                    float(payload.get("cutscene_seconds") or 0.0),
                    payload.get("start_time"),
                    payload.get("end_time"),
                    payload.get("original_duration_seconds"),
                    payload.get("source_acquisition_method"),
                    payload.get("source_sha256"),
                    to_relative_path(payload.get("source_file")),
                    payload.get("hook_text_en") or payload.get("hook_text"),
                    payload.get("hook_text_ar"),
                    payload.get("context_line"),
                    payload.get("closing_line"),
                    json.dumps(payload.get("labels") or [], ensure_ascii=False),
                    payload.get("claim_text"),
                    json.dumps(payload.get("content_flags") or [], ensure_ascii=False),
                    json.dumps(payload.get("platforms") or [], ensure_ascii=False),
                    int(human_approved),
                    to_relative_path(payload.get("permission_proof_uri")),
                    0,  # commercial_use hard-locked False
                    status,
                    int(publish_clearance),
                    int(bool(record.get("qa_passed", False))),
                    record.get("audio_strategy"),
                    to_relative_path(record.get("output_en")),
                    to_relative_path(record.get("output_ar")),
                    json.dumps(record.get("flags") or [], ensure_ascii=False),
                    json.dumps(record.get("gate_results") or {}, ensure_ascii=False),
                    created_at,
                    now,
                ),
            )

            conn.execute("DELETE FROM evidence WHERE candidate_id = ?", (candidate_id,))
            for ev in evidence_items:
                conn.execute(
                    "INSERT INTO evidence (candidate_id, evidence_id, url, note, game_version, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        candidate_id,
                        ev["id"],
                        ev["url"],
                        ev.get("note", ""),
                        ev.get("game_version", ""),
                        now,
                    ),
                )

            conn.execute(
                "INSERT INTO audit_log (candidate_id, from_status, to_status, actor, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    candidate_id,
                    existing["status"] if existing else None,
                    status,
                    "intake",
                    "Saved candidate record",
                    now,
                ),
            )

        return candidate_id

    def get_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM candidates WHERE candidate_id = ?", (candidate_id,)
            ).fetchone()
            return self._row_to_dict(conn, row) if row else None

    def list_candidates(
        self, status: str | None = None, since_days: int | None = None
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM candidates WHERE 1=1"
        params: list[Any] = []
        if status:
            query += " AND status = ?"
            params.append(status)
        if since_days is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=since_days)).isoformat()
            query += " AND created_at >= ?"
            params.append(cutoff)
        query += " ORDER BY created_at DESC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._row_to_dict(conn, r) for r in rows]

    def find_by_canonical_url(self, source_url: str) -> list[dict[str, Any]]:
        canon = canonicalize_source_url(source_url)
        if not canon:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM candidates WHERE canonical_source_url = ? ORDER BY created_at DESC",
                (canon,),
            ).fetchall()
            return [self._row_to_dict(conn, r) for r in rows]

    def find_by_topic_key(
        self, topic_key: str, window_days: int = 7
    ) -> list[dict[str, Any]]:
        if not topic_key:
            return []
        cutoff = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM candidates WHERE topic_key = ? AND created_at >= ? "
                "ORDER BY created_at DESC",
                (topic_key, cutoff),
            ).fetchall()
            return [self._row_to_dict(conn, r) for r in rows]

    def transition_status(
        self,
        candidate_id: str,
        new_status: str,
        actor: str = "system",
        note: str = "",
    ) -> dict[str, Any]:
        if new_status not in LIFECYCLE_STATES:
            raise LifecycleError(f"Unknown lifecycle state: {new_status!r}")

        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM candidates WHERE candidate_id = ?", (candidate_id,)
            ).fetchone()
            if not row:
                raise LifecycleError(f"Candidate not found: {candidate_id}")

            current = row["status"]
            if new_status != current and new_status not in ALLOWED_TRANSITIONS.get(current, set()):
                raise LifecycleError(
                    f"Forbidden lifecycle transition for {candidate_id}: {current} -> {new_status}"
                )

            if new_status == "approved":
                if not bool(row["qa_passed"]):
                    raise LifecycleError("Cannot approve a candidate before QA passes.")
                if row["source_type"] == "creator_clip" and not bool(row["human_approved"]):
                    raise LifecycleError(
                        "Cannot approve creator_clip without human_approved=True."
                    )

            if new_status == "published" and not bool(row["publish_clearance"]):
                raise LifecycleError(
                    "Cannot mark published without publish_clearance=True (must be approved first)."
                )

            publish_clearance = int(new_status in ("approved", "published"))
            now = _now_iso()
            conn.execute(
                "UPDATE candidates SET status = ?, publish_clearance = ?, updated_at = ? "
                "WHERE candidate_id = ?",
                (new_status, publish_clearance, now, candidate_id),
            )
            conn.execute(
                "INSERT INTO audit_log (candidate_id, from_status, to_status, actor, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (candidate_id, current, new_status, actor, note, now),
            )
            updated = conn.execute(
                "SELECT * FROM candidates WHERE candidate_id = ?", (candidate_id,)
            ).fetchone()
            return self._row_to_dict(conn, updated)

    def record_permission(
        self,
        candidate_id: str,
        human_approved: bool,
        proof_uri: str | None = None,
        actor: str = "operator",
    ) -> dict[str, Any]:
        now = _now_iso()
        rel_proof = to_relative_path(proof_uri)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status, permission_proof_uri FROM candidates WHERE candidate_id = ?",
                (candidate_id,),
            ).fetchone()
            if not row:
                raise LifecycleError(f"Candidate not found: {candidate_id}")

            effective_proof = rel_proof if rel_proof is not None else row["permission_proof_uri"]
            conn.execute(
                "UPDATE candidates SET human_approved = ?, permission_proof_uri = ?, updated_at = ? "
                "WHERE candidate_id = ?",
                (int(bool(human_approved)), effective_proof, now, candidate_id),
            )
            conn.execute(
                "INSERT INTO audit_log (candidate_id, from_status, to_status, actor, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    candidate_id,
                    row["status"],
                    row["status"],
                    actor,
                    f"human_approved={bool(human_approved)}, proof={effective_proof or 'none'}",
                    now,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM candidates WHERE candidate_id = ?", (candidate_id,)
            ).fetchone()
            return self._row_to_dict(conn, updated)

    def record_render_outputs(
        self,
        candidate_id: str,
        output_en: str | None,
        output_ar: str | None,
        audio_strategy: str,
        qa_passed: bool,
    ) -> dict[str, Any]:
        now = _now_iso()
        rel_en = to_relative_path(output_en)
        rel_ar = to_relative_path(output_ar)
        next_status = "qa_passed" if qa_passed else "qa_failed"
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status FROM candidates WHERE candidate_id = ?", (candidate_id,)
            ).fetchone()
            if not row:
                raise LifecycleError(f"Candidate not found: {candidate_id}")

            conn.execute(
                "UPDATE candidates SET output_en = ?, output_ar = ?, audio_strategy = ?, "
                "qa_passed = ?, status = ?, updated_at = ? WHERE candidate_id = ?",
                (rel_en, rel_ar, audio_strategy, int(qa_passed), next_status, now, candidate_id),
            )
            conn.execute(
                "INSERT INTO audit_log (candidate_id, from_status, to_status, actor, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    candidate_id,
                    row["status"],
                    next_status,
                    "pipeline",
                    f"audio_strategy={audio_strategy}, qa_passed={qa_passed}",
                    now,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM candidates WHERE candidate_id = ?", (candidate_id,)
            ).fetchone()
            return self._row_to_dict(conn, updated)

    def record_publication(
        self,
        candidate_id: str,
        platform: str,
        variant_lang: str,
        post_url: str,
        actor: str = "operator",
    ) -> None:
        now = _now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT source_type, human_approved, publish_clearance, commercial_use, qa_passed, status "
                "FROM candidates WHERE candidate_id = ?",
                (candidate_id,),
            ).fetchone()
            if not row:
                raise LifecycleError(f"Candidate not found: {candidate_id}")
            if bool(row["commercial_use"]):
                raise LifecycleError("Cannot publish: commercial_use is locked False.")
            if not bool(row["qa_passed"]):
                raise LifecycleError("Cannot publish before QA passes.")
            if row["source_type"] == "creator_clip" and not bool(row["human_approved"]):
                raise LifecycleError("Cannot publish creator_clip without human_approved=True.")
            if not bool(row["publish_clearance"]):
                raise LifecycleError("Cannot publish without publish_clearance=True (approve first).")

            conn.execute(
                "INSERT INTO publications (candidate_id, platform, variant_lang, post_url, published_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (candidate_id, platform, variant_lang, post_url, now),
            )
            if row["status"] != "published":
                conn.execute(
                    "UPDATE candidates SET status = 'published', updated_at = ? WHERE candidate_id = ?",
                    (now, candidate_id),
                )
                conn.execute(
                    "INSERT INTO audit_log (candidate_id, from_status, to_status, actor, note, created_at) "
                    "VALUES (?, ?, 'published', ?, ?, ?)",
                    (candidate_id, row["status"], actor, f"Published {variant_lang} on {platform}", now),
                )

    def record_takedown(
        self, candidate_id: str, reason: str, actor: str = "operator"
    ) -> dict[str, Any]:
        now = _now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status FROM candidates WHERE candidate_id = ?", (candidate_id,)
            ).fetchone()
            if not row:
                raise LifecycleError(f"Candidate not found: {candidate_id}")
            conn.execute(
                "UPDATE candidates SET status = 'taken_down', publish_clearance = 0, "
                "human_approved = 0, updated_at = ? WHERE candidate_id = ?",
                (now, candidate_id),
            )
            conn.execute(
                "UPDATE publications SET removed_at = ? WHERE candidate_id = ? AND removed_at IS NULL",
                (now, candidate_id),
            )
            conn.execute(
                "INSERT INTO audit_log (candidate_id, from_status, to_status, actor, note, created_at) "
                "VALUES (?, ?, 'taken_down', ?, ?, ?)",
                (candidate_id, row["status"], actor, reason, now),
            )
            updated = conn.execute(
                "SELECT * FROM candidates WHERE candidate_id = ?", (candidate_id,)
            ).fetchone()
            return self._row_to_dict(conn, updated)

    def flag_outdated_guides(self, current_patch_tag: str) -> list[str]:
        """Flag guides/discoveries/patch changes from prior patches as stale."""
        tag = current_patch_tag.strip()
        if not tag:
            return []
        now = _now_iso()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT candidate_id FROM candidates "
                "WHERE category IN ('fast_guide', 'new_discovery', 'patch_change') "
                "AND (patch_tag IS NULL OR patch_tag != ?) "
                "AND status != 'taken_down' AND stale_after_patch = 0",
                (tag,),
            ).fetchall()
            ids = [r["candidate_id"] for r in rows]
            if ids:
                conn.executemany(
                    "UPDATE candidates SET stale_after_patch = 1, updated_at = ? "
                    "WHERE candidate_id = ?",
                    [(now, cid) for cid in ids],
                )
            return ids

    def export_sheet_csv(self, output_path: Path | str) -> Path:
        """Export canonical state to CSV for Google Sheets sync."""
        target = Path(output_path)
        ensure_parent(target)
        columns = [
            "candidate_id",
            "status",
            "source_type",
            "source_url",
            "canonical_source_url",
            "creator_name",
            "topic_summary",
            "topic_key",
            "category",
            "sensitivity",
            "game_version",
            "patch_tag",
            "stale_after_patch",
            "human_approved",
            "permission_proof_uri",
            "commercial_use",
            "publish_clearance",
            "qa_passed",
            "output_en",
            "output_ar",
            "created_at",
            "updated_at",
        ]
        items = self.list_candidates()
        with open(target, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            for item in items:
                writer.writerow({col: item.get(col) for col in columns})
        return target
