"""Canonical URL, topic_key, and multi-signal deduplication utilities.

Supports:
- Canonicalized ``source_url`` exact-match deduplication (YouTube watch/shorts/youtu.be,
  Twitch clips, TikTok, Instagram, X) stripping tracking query params.
- Normalized ``topic_key`` slug generation and 7-day keyword-overlap matching.
- ``game_version`` and ``patch_tag`` tracking so outdated guides can be flagged.
"""

import re
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

STOP_WORDS = frozenset(
    {
        "the", "a", "an", "in", "on", "at", "to", "for", "of", "is", "are",
        "and", "or", "it", "this", "that", "with", "from", "gta", "vi", "6",
        "you", "can", "how", "new", "was", "but", "not", "as", "by", "found",
        "secret", "clip", "video",
    }
)

TRACKING_QUERY_PARAMS = frozenset(
    {
        "si", "feature", "utm_source", "utm_medium", "utm_campaign",
        "utm_term", "utm_content", "fbclid", "igshid", "t", "s", "ref",
    }
)


def canonicalize_source_url(url: str | None) -> str:
    """Return a canonical, comparable form of ``url`` for exact-match deduplication."""
    raw = (url or "").strip()
    if not raw:
        return ""

    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if host.startswith("m."):
        host = host[2:]

    path = parsed.path.rstrip("/")
    query = parse_qs(parsed.query, keep_blank_values=False)

    # Normalize YouTube variants to youtube.com/watch?v=<id>
    if host == "youtu.be" and path.strip("/"):
        video_id = path.strip("/").split("/")[0]
        return f"youtube.com/watch?v={video_id}"

    if host in ("youtube.com", "music.youtube.com"):
        if path.startswith("/shorts/"):
            video_id = path.split("/shorts/", 1)[1].split("/")[0]
            if video_id:
                return f"youtube.com/watch?v={video_id}"
        if path == "/watch" and "v" in query and query["v"]:
            return f"youtube.com/watch?v={query['v'][0]}"

    # Strip tracking query parameters for other platforms
    filtered_qs = {
        k: v for k, v in sorted(query.items()) if k.lower() not in TRACKING_QUERY_PARAMS
    }
    encoded_qs = urlencode(filtered_qs, doseq=True)
    base = f"{host}{path}"
    return f"{base}?{encoded_qs}" if encoded_qs else base


def keywords(text: str | None) -> set[str]:
    """Extract normalized, non-stopword tokens from English or Arabic text."""
    if not text:
        return set()
    cleaned = re.sub(r"[^\w\u0600-\u06FF\s-]", " ", text.lower())
    tokens = {tok.strip("-_") for tok in cleaned.split() if tok.strip("-_")}
    return {tok for tok in tokens if tok and tok not in STOP_WORDS}


def normalize_topic_key(topic_summary: str | None) -> str:
    """Deterministic canonical ``topic_key`` from a summary string."""
    tokens = sorted(keywords(topic_summary))
    if not tokens:
        raw = re.sub(r"[^a-z0-9\u0600-\u06FF]+", "-", (topic_summary or "").lower()).strip("-")
        return raw[:80]
    return "-".join(tokens[:12])


def normalize_evidence_list(candidate: dict[str, Any]) -> list[dict[str, str]]:
    """Coerce structured ``evidence`` or legacy ``evidence_link`` into canonical list.

    Each item has keys: ``id``, ``url``, ``note``, ``game_version``.
    """
    raw_evidence = candidate.get("evidence")
    default_version = str(candidate.get("game_version") or "").strip()
    items: list[dict[str, str]] = []

    if isinstance(raw_evidence, list):
        for idx, entry in enumerate(raw_evidence, start=1):
            if isinstance(entry, dict):
                url = str(entry.get("url") or "").strip()
                note = str(entry.get("note") or "").strip()
                evd_id = str(entry.get("id") or f"EVD-{idx}").strip()
                ver = str(entry.get("game_version") or default_version).strip()
                if url or note:
                    items.append(
                        {"id": evd_id, "url": url, "note": note, "game_version": ver}
                    )
            elif isinstance(entry, str) and entry.strip():
                items.append(
                    {
                        "id": f"EVD-{idx}",
                        "url": entry.strip(),
                        "note": "",
                        "game_version": default_version,
                    }
                )
    elif isinstance(raw_evidence, str) and raw_evidence.strip():
        items.append(
            {
                "id": "EVD-1",
                "url": raw_evidence.strip(),
                "note": "",
                "game_version": default_version,
            }
        )

    # Backward compatibility: single evidence_link field
    legacy_link = str(candidate.get("evidence_link") or "").strip()
    if legacy_link and not any(it.get("url") == legacy_link for it in items):
        items.append(
            {
                "id": f"EVD-{len(items) + 1}",
                "url": legacy_link,
                "note": str(candidate.get("claim_text") or "").strip(),
                "game_version": default_version,
            }
        )

    return items
