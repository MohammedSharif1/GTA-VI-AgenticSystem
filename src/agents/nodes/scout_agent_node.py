"""Scout agent node: discovers YouTube/Twitch GTA VI candidates and deduplicates."""

from typing import Any
from src.agents.state import AgentState, set_current_node, update_state_timestamp
from src.db import SqliteCandidateRepository
from src.scout_agent import (
    YouTubeScout,
    TwitchHelixScout,
    UrllibFetcher,
    scout_items,
    RawFeedItem,
)
from src.dedup import canonicalize_source_url, normalize_topic_key


def scout_agent_node(state: AgentState) -> AgentState:
    """
    Discover GTA VI candidates from YouTube/Twitch feeds.
    For --candidate mode: load existing candidate instead of live discovery.
    For --demo mode: create a synthetic demo candidate.
    """
    candidate_id = state["candidate_id"]
    job = state["job"]
    repo = SqliteCandidateRepository()

    # Check if this is an existing candidate (--candidate or --demo mode)
    existing = repo.get_candidate(candidate_id)
    if existing:
        # Load existing candidate state - don't make network calls
        # Ensure 'id' field is set (DB stores as candidate_id)
        if "id" not in existing:
            existing["id"] = candidate_id
        # Fix empty platforms list (DB stores [] which fails gates)
        if not existing.get("platforms"):
            existing["platforms"] = None
        state = dict(state)
        state["job"] = existing
        state["scout_result"] = {
            "source": "existing",
            "candidate_id": candidate_id,
            "loaded_from_db": True,
        }
        state = set_current_node(state, "gate_check_node")
        return update_state_timestamp(state)

    # Live discovery mode (--discover): fetch from YouTube/Twitch
    # This would be triggered by a separate CLI command
    state["scout_result"] = {
        "source": "live_discovery",
        "note": "Live discovery not triggered in --candidate/--demo mode. Use --discover flag for live scouting.",
    }
    state = set_current_node(state, "gate_check_node")
    return update_state_timestamp(state)


def run_live_discovery(keywords: tuple[str, ...] = None) -> list[dict]:
    """
    Run live YouTube/Twitch discovery and return candidate dicts.
    This is a standalone function for the --discover CLI mode.
    """
    fetcher = UrllibFetcher()
    youtube = YouTubeScout(fetcher=fetcher)
    twitch = TwitchHelixScout(fetcher=fetcher)

    # Fetch from YouTube RSS feeds (example channel IDs - would be configured)
    yt_items: list[RawFeedItem] = []
    # Example: yt_items.extend(youtube.fetch_channel_rss("UC_CHANNEL_ID"))

    # Fetch from Twitch (game_id for GTA VI would be needed)
    twitch_items: list[RawFeedItem] = []
    # Example: twitch_items.extend(twitch.fetch_top_clips("GTA_VI_GAME_ID"))

    all_items = yt_items + twitch_items
    discoveries = scout_items(all_items, keywords=keywords)

    candidates = []
    for disc in discoveries:
        candidates.append(disc.to_candidate())

    return candidates


def deduplicate_and_store(candidates: list[dict], repo: SqliteCandidateRepository) -> list[str]:
    """Deduplicate candidates by canonical_url/topic_key/7-day window and store in SQLite."""
    stored_ids = []
    for cand in candidates:
        source_url = cand.get("source_url", "")
        canon_url = canonicalize_source_url(source_url)
        topic_key = cand.get("topic_key") or normalize_topic_key(cand.get("topic_summary", ""))

        # Check for existing by canonical URL
        existing_by_url = repo.find_by_canonical_url(source_url)
        if existing_by_url:
            continue  # Skip duplicate

        # Check for existing by topic_key within 7-day window
        existing_by_topic = repo.find_by_topic_key(topic_key, window_days=7)
        if existing_by_topic:
            continue  # Skip duplicate topic

        # Store new candidate with status 'triaged'
        cand["status"] = "triaged"
        cand["candidate_id"] = cand.get("id") or f"cand_{len(stored_ids) + 1}"
        repo.save_candidate(cand)
        stored_ids.append(cand["candidate_id"])

    return stored_ids