#!/usr/bin/env python3
"""The Find Feed — Phase 1 intake, triage, and SQLite ledger CLI.

Deterministic local intake tool supporting:
- Source polymorphism (``operator_original``, ``official_rockstar``, ``creator_clip``)
- Non-blocking creator permission (optional ``permission_proof_uri`` warns if missing,
  keeping ``publish_clearance = False`` without blocking downstream editing/rendering/QA)
- Canonicalized ``source_url`` exact-match + ``topic_key`` + 7-day duplicate check
- Structured ``evidence`` list + ``game_version`` / ``patch_tag``
- Canonical SQLite store (``data/find_feed.db``) + JSON snapshot + ``runs.jsonl``
- Relative asset paths anchored to ``FIND_FEED_ROOT`` / ``MEDIA_ROOT``

Usage:
    python src/find_feed.py --example
    python src/find_feed.py --input candidate.json
    python src/find_feed.py --interactive
    python src/find_feed.py --input candidate.json --emit-job jobs/new.yaml
    python src/find_feed.py --scout-youtube-rss <CHANNEL_ID>
"""

import argparse
import json
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.db import LifecycleError, SqliteCandidateRepository  # noqa: E402
from src.dedup import (  # noqa: E402
    canonicalize_source_url,
    keywords,
    normalize_evidence_list,
    normalize_topic_key,
)
from src.hook_agent import run_hook_agent  # noqa: E402
from src.job import job_from_candidate, write_job  # noqa: E402
from src.optout import find_opt_out_match, load_opt_out_list  # noqa: E402
from src.paths import candidates_dir, runs_log_path, to_relative_path  # noqa: E402
from src.policy import (  # noqa: E402
    BLOCKED_SENSITIVITY,
    SENSITIVITY_LEVELS,
    VALID_CATEGORIES,
    VALID_SOURCE_TYPES,
    PolicyError,
    load_policy,
    resolve_category,
)
from src.scout_agent import YouTubeScout, scout_items  # noqa: E402

DUPLICATE_WINDOW_DAYS = 7
DUPLICATE_OVERLAP_THRESHOLD = 0.5

PERMISSION_REMINDER = (
    "REMINDER: creator_clip requires human_approved=True before public posting. "
    "Editing, voiceover, subtitles, and QA may proceed while pending."
)

SAMPLE_CANDIDATE = {
    "source_type": "creator_clip",
    "source_url": "https://youtube.com/watch?v=EXAMPLE",
    "creator_name": "ViceCityExplorer",
    "creator_channel_url": "https://youtube.com/@ViceCityExplorer",
    "topic_summary": "Hidden underwater cave off Vice Beach leads to a submarine bunker",
    "category": "new_discovery",
    "sensitivity": "Green",
    "start_time": 14.5,
    "end_time": 42.0,
    "cutscene_seconds": 0.0,
    "claim_text": "Submarine bunker accessible through Vice Beach underwater cave",
    "evidence": [
        {
            "id": "EVD-1",
            "url": "https://reddit.com/r/GTA6/comments/EXAMPLE",
            "note": "Original discovery post",
            "game_version": "1.00",
        }
    ],
    "licensed_music_audible": False,
    "has_creator_speech": True,
    "content_flags": [],
    "game_version": "1.00",
    "patch_tag": "launch-day-1",
    "language_spoken": "en",
    "hook_text_en": "HIDDEN SUBMARINE BUNKER IN VICE BEACH?",
    "hook_text_ar": "مخبأ غواصة سري في فايس بيتش؟",
    "context_line": "Found underwater off Vice Beach",
    "closing_line": "Would you explore this bunker?",
    "commercial_use": False,
    "human_approved": False,
    "permission_proof_uri": None,
    "notes": "Creator speaks English. Good visual quality. No radio music.",
}


class TriageInputError(ValueError):
    """Raised when a candidate file cannot be read as a JSON object."""


def new_candidate_id(now: datetime | None = None) -> str:
    """Sortable, collision-resistant identifier."""
    moment = now or datetime.now(timezone.utc)
    return f"{moment.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


def load_recent_candidates(window_days: int = DUPLICATE_WINDOW_DAYS) -> list[dict[str, Any]]:
    """Load candidate records from SQLite + JSON snapshots within ``window_days``."""
    seen_ids: set[str] = set()
    recent: list[dict[str, Any]] = []

    try:
        repo = SqliteCandidateRepository()
        for row in repo.list_candidates(since_days=window_days):
            cid = str(row.get("candidate_id") or "")
            if cid:
                seen_ids.add(cid)
            recent.append(row)
    except Exception:
        pass

    cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)
    directory = candidates_dir()
    if directory.exists():
        for path in sorted(directory.glob("*.json")):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    record = json.load(handle)
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(record, dict):
                continue
            cid = str(record.get("candidate_id") or "")
            if cid and cid in seen_ids:
                continue
            moment = _parse_timestamp(record.get("timestamp"))
            if moment is not None and moment >= cutoff:
                recent.append(record)
    return recent


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def find_likely_duplicates(
    topic: str,
    recent: list[dict[str, Any]],
    source_url: str | None = None,
) -> list[dict[str, str]]:
    """Multi-signal duplicate check: canonical URL exact match + topic_key + keyword overlap."""
    canon_target = canonicalize_source_url(source_url)
    target_topic_key = normalize_topic_key(topic)
    words = keywords(topic)

    matches: list[dict[str, str]] = []
    seen_match_ids: set[str] = set()

    for record in recent:
        cid = str(record.get("candidate_id") or "?")
        existing_summary = saved_topic_summary(record)
        existing_url = canonicalize_source_url(saved_source_url(record))
        existing_key = str(
            record.get("topic_key")
            or (record.get("input") or {}).get("topic_key")
            or normalize_topic_key(existing_summary)
        )

        # 1. Exact canonical source_url match
        if canon_target and existing_url and canon_target == existing_url:
            if cid not in seen_match_ids:
                seen_match_ids.add(cid)
                matches.append(
                    {
                        "candidate_id": cid,
                        "topic_summary": existing_summary,
                        "overlap": "exact canonical source_url match",
                    }
                )
            continue

        # 2. Exact normalized topic_key match
        if target_topic_key and existing_key and target_topic_key == existing_key:
            if cid not in seen_match_ids:
                seen_match_ids.add(cid)
                matches.append(
                    {
                        "candidate_id": cid,
                        "topic_summary": existing_summary,
                        "overlap": f"topic_key match ({target_topic_key})",
                    }
                )
            continue

        # 3. Keyword overlap
        if not words:
            continue
        existing_words = keywords(existing_summary)
        if not existing_words:
            continue
        overlap = words & existing_words
        ratio = len(overlap) / len(words)
        if ratio >= DUPLICATE_OVERLAP_THRESHOLD and cid not in seen_match_ids:
            seen_match_ids.add(cid)
            matches.append(
                {
                    "candidate_id": cid,
                    "topic_summary": existing_summary,
                    "overlap": ", ".join(sorted(overlap)),
                }
            )
    return matches


def triage_candidate(
    candidate: dict[str, Any],
    recent: list[dict[str, Any]] | None = None,
    generate_hooks: bool = True,
) -> dict[str, Any]:
    """Validate a candidate against deterministic rules and return the triage record."""
    try:
        policy = load_policy()
    except PolicyError as exc:
        raise PolicyError(f"Policy configuration unusable: {exc}") from exc

    if not isinstance(candidate, dict):
        raise TriageInputError(
            f"Candidate must be a JSON object, got {type(candidate).__name__}."
        )

    normalized_input = dict(candidate)
    if normalized_input.get("source_file"):
        normalized_input["source_file"] = to_relative_path(str(normalized_input["source_file"]))
    if normalized_input.get("permission_proof_uri"):
        normalized_input["permission_proof_uri"] = to_relative_path(
            str(normalized_input["permission_proof_uri"])
        )

    now = datetime.now(timezone.utc)
    flags: list[str] = []
    missing: list[str] = []
    gates: dict[str, bool | None] = {}
    status = "accepted"

    def fail(reason: str, gate: str, *, blocking: bool = False) -> None:
        nonlocal status
        flags.append(reason)
        gates[gate] = False
        status = (
            "blocked"
            if blocking
            else ("needs_review" if status == "accepted" else status)
        )

    # Gate 0: source_type polymorphism
    source_type = str(normalized_input.get("source_type") or "creator_clip").strip()
    normalized_input["source_type"] = source_type
    if source_type not in VALID_SOURCE_TYPES:
        fail(
            f"Unknown source_type {source_type!r}. Valid: {', '.join(VALID_SOURCE_TYPES)}.",
            "source_type_valid",
            blocking=True,
        )
    else:
        gates["source_type_valid"] = True

    if source_type == "official_rockstar" and not normalized_input.get("creator_name"):
        normalized_input["creator_name"] = "Rockstar Games"
    elif source_type == "operator_original" and not normalized_input.get("creator_name"):
        normalized_input["creator_name"] = "The Find Feed"

    # Gate 1: required fields (adapted per source_type)
    required = ["topic_summary", "category", "sensitivity"]
    if source_type == "creator_clip":
        required.extend(["source_url", "creator_name"])
    elif source_type == "official_rockstar":
        required.append("source_url")

    for field_name in required:
        value = normalized_input.get(field_name)
        if value is None or value == "":
            missing.append(field_name)
    gates["required_fields"] = not missing
    if missing:
        flags.append(f"Missing required fields: {', '.join(missing)}")
        if status == "accepted":
            status = "needs_review"

    # Gate 2: category (resolving legacy aliases)
    raw_cat = normalized_input.get("category")
    category = resolve_category(str(raw_cat)) if raw_cat else None
    if category:
        normalized_input["category"] = category
    if category and category not in VALID_CATEGORIES:
        fail(
            f"Unknown category {raw_cat!r}. Valid: {', '.join(VALID_CATEGORIES)}.",
            "valid_category",
        )
    else:
        gates["valid_category"] = bool(category)

    # Gate 3: hard-blocked content traits (R9)
    raw_flags = normalized_input.get("content_flags") or []
    if isinstance(raw_flags, str):
        raw_flags = [raw_flags]
    if not isinstance(raw_flags, list):
        fail("content_flags must be a list of traits.", "content_traits_allowed")
    else:
        disallowed = [f for f in raw_flags if f in policy.hard_blocked_traits]
        unknown = [f for f in raw_flags if f not in policy.hard_blocked_traits]
        gates["content_traits_allowed"] = not disallowed
        for trait in disallowed:
            fail(
                f"Content trait {trait!r} is hard-blocked (R9).",
                "content_traits_allowed",
                blocking=True,
            )
        for trait in unknown:
            flags.append(
                f"Unrecognised content trait {trait!r}. Add it to config/blocked_content.yaml."
            )

    # Gate 4: sensitivity
    sensitivity = normalized_input.get("sensitivity")
    if sensitivity == BLOCKED_SENSITIVITY:
        fail(
            f"Sensitivity {BLOCKED_SENSITIVITY!r} is hard-blocked in the current phase.",
            "sensitivity_ok",
            blocking=True,
        )
    elif sensitivity and sensitivity not in SENSITIVITY_LEVELS:
        fail(
            f"Unknown sensitivity {sensitivity!r}. Valid: {', '.join(SENSITIVITY_LEVELS)}.",
            "sensitivity_ok",
        )
    else:
        gates["sensitivity_ok"] = sensitivity in SENSITIVITY_LEVELS

    # Timing & cutscene checks
    start, end = normalized_input.get("start_time"), normalized_input.get("end_time")
    duration: float | None = None
    if start is not None and end is not None:
        try:
            duration = float(end) - float(start)
        except (TypeError, ValueError):
            fail("start_time and end_time must be numeric seconds.", "duration_ok")
        else:
            if duration <= 0:
                fail(
                    f"Invalid window: end_time must be after start_time ({duration:.1f}s).",
                    "duration_ok",
                    blocking=True,
                )
            elif duration > policy.limits.max_excerpt_seconds:
                fail(
                    f"Excerpt {duration:.1f}s exceeds the "
                    f"{policy.limits.max_excerpt_seconds:.0f}s source limit (R2).",
                    "duration_ok",
                    blocking=True,
                )
            else:
                gates["duration_ok"] = True
    else:
        gates["duration_ok"] = None

    cutscene_raw = normalized_input.get("cutscene_seconds") or 0
    if duration and duration > 0:
        try:
            ratio = float(cutscene_raw) / duration
        except (TypeError, ValueError):
            fail("cutscene_seconds must be numeric.", "cutscene_ratio_ok")
        else:
            if ratio > policy.limits.max_cutscene_ratio:
                fail(
                    f"Cutscene content is {ratio:.0%} of the excerpt, above the "
                    f"{policy.limits.max_cutscene_ratio:.0%} limit (R9).",
                    "cutscene_ratio_ok",
                    blocking=True,
                )
            else:
                gates["cutscene_ratio_ok"] = True
    else:
        gates["cutscene_ratio_ok"] = True

    # Gate 5: multi-evidence claim alignment (Decision 8)
    evidence_items = normalize_evidence_list(normalized_input)
    normalized_input["evidence"] = evidence_items
    claim = str(normalized_input.get("claim_text") or "").strip()
    if claim and not any(it.get("url") for it in evidence_items):
        fail("A factual claim has no evidence URL (R8).", "claim_evidence_ok")
    else:
        gates["claim_evidence_ok"] = True

    # Gate 6: commercial_use lock (Decision 9 Option A)
    if bool(normalized_input.get("commercial_use", False)) and not policy.governance.commercial_use:
        fail(
            "commercial_use=True is blocked under Option A non-commercial posture.",
            "non_commercial_locked",
            blocking=True,
        )
    else:
        normalized_input["commercial_use"] = False
        gates["non_commercial_locked"] = True

    # Gate 7: licensed music instruction
    music_audible = bool(
        normalized_input.get("licensed_music_audible")
        or normalized_input.get("has_licensed_music")
        or normalized_input.get("licensed_music_present")
        or False
    )
    gates["music_ok"] = not music_audible
    if music_audible:
        flags.append(
            "Licensed or radio music is audible: pipeline will attempt local stem "
            "separation or mute + edge-tts fallback (R10)."
        )

    # Gate 8: creator opt-out (only for creator_clip)
    if source_type == "creator_clip":
        match = find_opt_out_match(
            normalized_input.get("creator_name"),
            normalized_input.get("creator_channel_url"),
            load_opt_out_list(),
        )
        gates["not_blocked_creator"] = match is None
        if match:
            fail(match.describe(), "not_blocked_creator", blocking=True)
    else:
        gates["not_blocked_creator"] = True

    # Hook banner generation (Decision 6)
    if generate_hooks and (
        not normalized_input.get("hook_text_en") or not normalized_input.get("hook_text_ar")
    ):
        normalized_input, _ = run_hook_agent(normalized_input)
    gates["hook_banner_ready"] = bool(
        normalized_input.get("hook_text_en") and normalized_input.get("hook_text_ar")
    )

    # Canonical dedup keys + advisory check
    canon_url = canonicalize_source_url(normalized_input.get("source_url"))
    topic_key = normalize_topic_key(normalized_input.get("topic_summary"))
    normalized_input["canonical_source_url"] = canon_url
    normalized_input["topic_key"] = topic_key

    pool = recent if recent is not None else load_recent_candidates()
    duplicates = find_likely_duplicates(
        str(normalized_input.get("topic_summary") or ""),
        pool,
        source_url=normalized_input.get("source_url"),
    )
    if duplicates:
        flags.append(
            f"Possible duplicate of {len(duplicates)} recent topic(s)/URL(s); "
            "check before rendering."
        )

    # Decision 1: non-blocking permission reminder & warning if proof missing
    human_approved = bool(normalized_input.get("human_approved", False))
    proof_uri = str(normalized_input.get("permission_proof_uri") or "").strip()
    if source_type == "creator_clip":
        if not proof_uri:
            flags.append(
                "WARNING: No permission_proof_uri attached for creator_clip. "
                "publish_clearance stays False (non-blocking for editing/rendering/QA)."
            )
        if not human_approved:
            flags.append(PERMISSION_REMINDER)
    elif source_type == "official_rockstar":
        flags.append("INFO: official_rockstar bypasses creator permission; Rockstar attribution applies.")
    elif source_type == "operator_original":
        flags.append("INFO: operator_original bypasses creator permission & attribution overlays.")

    # Publish clearance is NEVER granted by triage
    return {
        "candidate_id": new_candidate_id(now),
        "timestamp": now.isoformat(),
        "status": status,
        "source_type": source_type,
        "canonical_source_url": canon_url,
        "topic_key": topic_key,
        "input": normalized_input,
        "flags": flags,
        "missing_fields": missing,
        "possible_duplicates": duplicates,
        "gate_results": gates,
        "music_audible": music_audible,
        "human_approved": human_approved,
        "permission_proof_uri": proof_uri or None,
        "commercial_use": False,
        "publish_clearance": False,
        "permission_verified": human_approved and source_type == "creator_clip",
    }


def saved_topic_summary(record: dict[str, Any]) -> str:
    nested = record.get("input")
    if isinstance(nested, dict):
        return str(nested.get("topic_summary") or "")
    return str(record.get("topic_summary") or "")


def saved_source_url(record: dict[str, Any]) -> str:
    nested = record.get("input")
    if isinstance(nested, dict):
        return str(nested.get("source_url") or "")
    return str(record.get("source_url") or "")


def save_candidate_record(
    record: dict[str, Any], persist_db: bool = True
) -> Path:
    """Persist the triage record to JSON snapshot and SQLite canonical DB."""
    directory = candidates_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{record['candidate_id']}.json"
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(record, handle, ensure_ascii=False, indent=2)

    if persist_db:
        try:
            SqliteCandidateRepository().save_candidate(record)
        except LifecycleError:
            pass
    return path


def append_run_log(record: dict[str, Any]) -> Path:
    """Append a one-line summary to ``logs/runs.jsonl``."""
    path = runs_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    summary = {
        "candidate_id": record["candidate_id"],
        "timestamp": record["timestamp"],
        "status": record["status"],
        "source_type": record.get("source_type", "creator_clip"),
        "flags_count": len(record["flags"]),
        "missing_fields_count": len(record["missing_fields"]),
        "duplicates_count": len(record["possible_duplicates"]),
        "music_audible": record.get("music_audible", False),
        "commercial_use": False,
        "publish_clearance": False,
        "human_approved": bool(record.get("human_approved", False)),
    }
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(summary, ensure_ascii=False) + "\n")
    return path


def print_triage(record: dict[str, Any]) -> None:
    """Print a readable triage summary."""
    status = str(record["status"]).upper()
    icon = {"ACCEPTED": "OK", "BLOCKED": "XX", "NEEDS_REVIEW": "??"}.get(status, "--")
    source = record["input"]

    print()
    print("=" * 72)
    print(f"  [{icon}] Candidate {record['candidate_id']} — {status}")
    print("=" * 72)
    print(f"  Source Type: {source.get('source_type', 'creator_clip')}")
    print(f"  Topic:       {source.get('topic_summary', '(none)')}")
    print(f"  Topic Key:   {record.get('topic_key', '-')}")
    print(f"  Creator:     {source.get('creator_name', '(unknown)')}")
    print(f"  Category:    {source.get('category', '-')}")
    print(f"  Sensitivity: {source.get('sensitivity', '-')}")
    print(f"  Patch/Ver:   {source.get('game_version', '-')} / {source.get('patch_tag', '-')}")
    print(f"  Hook EN:     {source.get('hook_text_en', '-')}")
    print(f"  Hook AR:     {source.get('hook_text_ar', '-')}")
    print()
    print("  Gates:")
    for gate, passed in record["gate_results"].items():
        mark = "pass" if passed is True else ("FAIL" if passed is False else "n/a ")
        print(f"    [{mark}] {gate}")
    print()

    if record["flags"]:
        print(f"  Flags ({len(record['flags'])}):")
        for flag in record["flags"]:
            print(f"    - {flag}")
        print()

    if record["missing_fields"]:
        print(f"  Missing fields: {', '.join(record['missing_fields'])}")
        print()

    if record["possible_duplicates"]:
        print(f"  Possible duplicates in the last {DUPLICATE_WINDOW_DAYS} days:")
        for duplicate in record["possible_duplicates"]:
            print(f"    - [{duplicate['candidate_id']}] {duplicate['topic_summary']} ({duplicate['overlap']})")
        print()

    print("  Commercial use:      NO (locked Option A)")
    print("  Publish clearance:   NO (always requires the operator)")
    print("=" * 72)


def interactive_input() -> dict[str, Any]:
    """Collect candidate fields from the terminal."""
    print("\n--- The Find Feed: new candidate ---\n")
    candidate: dict[str, Any] = {}

    print(f"Source types: {', '.join(VALID_SOURCE_TYPES)}")
    source_type = input("Source type (default creator_clip): ").strip() or "creator_clip"
    candidate["source_type"] = source_type

    if source_type != "operator_original":
        candidate["source_url"] = input("Source URL: ").strip()
    if source_type == "creator_clip":
        candidate["creator_name"] = input("Creator name: ").strip()
        candidate["creator_channel_url"] = (
            input("Creator channel URL (optional): ").strip() or None
        )
        proof = input(
            "Optional permission proof (screenshot path / DM link, leave blank if pending): "
        ).strip()
        if proof:
            candidate["permission_proof_uri"] = proof
        approved = input("Permission already approved? (y/n, default n): ").strip().lower()
        candidate["human_approved"] = approved == "y"

    candidate["topic_summary"] = input("Topic summary (one line): ").strip()

    print(f"Categories: {', '.join(VALID_CATEGORIES)}")
    candidate["category"] = input("Category: ").strip()

    print(f"Sensitivity levels: {', '.join(SENSITIVITY_LEVELS)}")
    candidate["sensitivity"] = input("Sensitivity: ").strip()

    start = _prompt_float("Start time in seconds (optional): ")
    end = _prompt_float("End time in seconds (optional): ")
    if start is not None:
        candidate["start_time"] = start
    if end is not None:
        candidate["end_time"] = end

    cutscene = _prompt_float("Cutscene seconds (default 0): ")
    candidate["cutscene_seconds"] = cutscene if cutscene is not None else 0.0

    claim = input("Factual claim (optional): ").strip() or None
    candidate["claim_text"] = claim
    if claim:
        ev_url = input("Evidence URL for the claim: ").strip() or None
        if ev_url:
            candidate["evidence"] = [{"id": "EVD-1", "url": ev_url, "note": claim, "game_version": ""}]

    candidate["licensed_music_audible"] = (
        input("Licensed/radio music audible? (y/n, default n): ").strip().lower() == "y"
    )
    candidate["has_creator_speech"] = (
        input("Creator speaking in clip? (y/n, default y): ").strip().lower() != "n"
    )
    candidate["use_ai_voiceover"] = (
        input("Use free edge-tts English voiceover? (y/n, default n): ").strip().lower() == "y"
    )

    flags = input("Content traits, comma-separated (optional): ").strip()
    candidate["content_flags"] = [f.strip() for f in flags.split(",") if f.strip()]

    candidate["game_version"] = input("Game version (e.g. 1.00): ").strip() or None
    candidate["patch_tag"] = input("Patch tag (e.g. launch-day-1): ").strip() or None
    candidate["language_spoken"] = input("Language spoken (en / ar, default en): ").strip() or "en"
    candidate["hook_text_en"] = input("Hook banner EN (leave blank for hook_agent): ").strip() or None
    candidate["hook_text_ar"] = input("Hook banner AR (leave blank for hook_agent): ").strip() or None
    candidate["context_line"] = input("Context line (optional): ").strip() or None
    candidate["closing_line"] = input("Closing line (optional): ").strip() or None
    candidate["notes"] = input("Notes (optional): ").strip() or None

    return {k: v for k, v in candidate.items() if v is not None}


def _prompt_float(prompt: str) -> float | None:
    raw = input(prompt).strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        print(f"  (ignoring non-numeric value {raw!r})")
        return None


def _read_candidate_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise TriageInputError(f"Candidate file not found: {path}")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except json.JSONDecodeError as exc:
        raise TriageInputError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise TriageInputError(
            f"{path} must contain a JSON object, got {type(payload).__name__}."
        )
    return payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="The Find Feed — Phase 1 intake, triage, and canonical ledger",
        epilog=(
            "This tool validates and logs candidates. It never publishes or "
            "grants publish clearance."
        ),
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--example", action="store_true", help="Use the built-in sample candidate")
    group.add_argument("--input", metavar="FILE", help="Path to a candidate JSON file")
    group.add_argument("--interactive", action="store_true", help="Enter fields interactively")
    group.add_argument(
        "--scout-youtube-rss",
        metavar="CHANNEL_ID",
        help="Scout a public YouTube channel RSS feed for GTA VI candidates",
    )
    parser.add_argument(
        "--emit-job",
        metavar="PATH",
        help="Also write a render job YAML for this candidate",
    )
    parser.add_argument(
        "--source-file",
        metavar="PATH",
        help="Local media path to record in the emitted job (normalized relative)",
    )
    parser.add_argument(
        "--no-log",
        action="store_true",
        help="Do not write DB or file logs (useful for a dry test drive)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        if args.scout_youtube_rss:
            raw_items = YouTubeScout().fetch_channel_rss(args.scout_youtube_rss)
            discoveries = scout_items(raw_items)
            print(f"[Scout found {len(discoveries)} matching GTA VI candidates]")
            for disc in discoveries:
                rec = triage_candidate(disc.to_candidate())
                print_triage(rec)
                if not args.no_log:
                    save_candidate_record(rec)
                    append_run_log(rec)
            return 0

        if args.example:
            candidate = dict(SAMPLE_CANDIDATE)
            print("[Using the built-in sample candidate]")
        elif args.input:
            candidate = _read_candidate_file(Path(args.input))
        else:
            candidate = interactive_input()

        record = triage_candidate(candidate)
    except (TriageInputError, PolicyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print_triage(record)

    if not args.no_log:
        record_path = save_candidate_record(record)
        run_log = append_run_log(record)
        print(f"  Candidate record: {record_path}")
        print(f"  Run log:          {run_log}")
        print("  Canonical DB:     data/find_feed.db")

    if args.emit_job:
        job = job_from_candidate(
            record["input"],
            source_file=args.source_file,
            job_id=record["candidate_id"],
        )
        job["candidate_status"] = record["status"]
        job_path = write_job(job, Path(args.emit_job))
        print(f"  Job written:      {job_path}")
        print("  The job still requires human_approved=True (for creator_clip) and QA.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
