"""Automated discovery scouting agent interface (zero-cost / free-tier APIs).

Monitors:
- YouTube Data API v3 / public YouTube RSS channel feeds ($0, no key needed for RSS)
- Twitch Helix API (Top Clips / Stream Markers)

Scans titles, descriptions, chapters, and auto-captions for GTA VI keywords and
viral view-velocity spikes so the operator never has to scrub hours of raw streams.
All scraped text is treated strictly as untrusted data.
"""

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

from src.optout import find_opt_out_match, load_opt_out_list
from src.policy import VALID_CATEGORIES

DEFAULT_GTA6_KEYWORDS: tuple[str, ...] = (
    "gta vi",
    "gta 6",
    "grand theft auto vi",
    "grand theft auto 6",
    "leonida",
    "vice city",
    "vice beach",
    "port gellhorn",
    "lucia",
    "jason",
    "rockstar patch",
    "easter egg",
)

# Heuristic keyword -> editorial category hints
_CATEGORY_HINTS: dict[str, tuple[str, ...]] = {
    "patch_change": ("patch", "update", "nerf", "buff", "hotfix", "changed", "1.0"),
    "fast_guide": ("how to", "guide", "tutorial", "unlock", "fastest", "method", "tips"),
    "funny_moment": ("funny", "fail", "glitch", "ragdoll", "hilarious", "karma", "wtf"),
    "new_discovery": ("secret", "hidden", "easter egg", "found", "discovery", "mystery", "location"),
}


class HttpFetcher(Protocol):
    """Minimal HTTP GET protocol so network calls are easily testable."""

    def get_text(self, url: str, headers: dict[str, str] | None = None) -> str: ...


class UrllibFetcher:
    """Zero-dependency HTTP fetcher using Python stdlib."""

    def __init__(self, timeout: float = 15.0) -> None:
        self.timeout = timeout

    def get_text(self, url: str, headers: dict[str, str] | None = None) -> str:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "TheFindFeed-Scout/0.2", **(headers or {})},
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")


@dataclass(frozen=True)
class RawFeedItem:
    """Normalized metadata item returned by YouTube RSS, YouTube Data v3, or Twitch."""

    platform: str
    item_id: str
    source_url: str
    creator_name: str
    creator_channel_url: str
    title: str
    description: str = ""
    chapters: tuple[str, ...] = ()
    auto_captions: str = ""
    view_count: int = 0
    published_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    duration_seconds: float | None = None
    language_spoken: str = "en"
    baseline_views_per_hour: float = 100.0
    is_official_rockstar: bool = False


@dataclass(frozen=True)
class ScoutedDiscovery:
    """A candidate proposal scored and surfaced by ``scout_agent``."""

    platform: str
    source_type: str
    source_url: str
    creator_name: str
    creator_channel_url: str
    topic_summary: str
    category: str
    matched_keywords: tuple[str, ...]
    view_velocity_per_hour: float
    velocity_multiplier: float
    is_velocity_spike: bool
    suggested_window: tuple[float, float] | None
    language_spoken: str
    scout_score: float

    def to_candidate(self) -> dict[str, Any]:
        """Convert to a canonical intake candidate dict for ``find_feed``."""
        start, end = self.suggested_window or (0.0, 35.0)
        return {
            "source_type": self.source_type,
            "source_url": self.source_url,
            "creator_name": self.creator_name,
            "creator_channel_url": self.creator_channel_url,
            "topic_summary": self.topic_summary,
            "category": self.category,
            "sensitivity": "Green",
            "start_time": start,
            "end_time": end,
            "cutscene_seconds": 0.0,
            "language_spoken": self.language_spoken,
            "has_creator_speech": True,
            "licensed_music_audible": False,
            "commercial_use": False,
            "human_approved": False,
            "notes": (
                f"Scouted from {self.platform} | velocity={self.view_velocity_per_hour:.1f}/hr "
                f"({self.velocity_multiplier:.1f}x baseline) | keywords={', '.join(self.matched_keywords)}"
            ),
        }


def sanitize_untrusted_text(text: str | None, max_len: int = 240) -> str:
    """Strip control characters and collapse whitespace in scraped metadata."""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or ""))
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_len]


def match_keywords(
    item: RawFeedItem, keywords: tuple[str, ...] = DEFAULT_GTA6_KEYWORDS
) -> tuple[str, ...]:
    """Scan title, description, chapters, and auto-captions for keywords."""
    haystack = " ".join(
        [
            item.title,
            item.description,
            " ".join(item.chapters),
            item.auto_captions,
        ]
    ).lower()
    return tuple(kw for kw in keywords if kw.lower() in haystack)


def infer_category(item: RawFeedItem) -> str:
    """Infer one of the 5 VALID_CATEGORIES from metadata hints."""
    text = f"{item.title} {item.description} {' '.join(item.chapters)}".lower()
    for category, hints in _CATEGORY_HINTS.items():
        if any(h in text for h in hints):
            return category
    return VALID_CATEGORIES[-1]  # other_useful


def calculate_view_velocity(
    item: RawFeedItem, now: datetime | None = None
) -> tuple[float, float]:
    """Compute (views_per_hour, multiplier_vs_baseline)."""
    ref_now = now or datetime.now(timezone.utc)
    pub = item.published_at
    if pub.tzinfo is None:
        pub = pub.replace(tzinfo=timezone.utc)
    age_hours = max((ref_now - pub).total_seconds() / 3600.0, 0.25)
    velocity = item.view_count / age_hours
    baseline = max(item.baseline_views_per_hour, 1.0)
    return velocity, velocity / baseline


def suggest_excerpt_window(item: RawFeedItem) -> tuple[float, float] | None:
    """Suggest a <=40s excerpt window from chapter timestamps or description lines."""
    chapter_ts_re = re.compile(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})")
    candidates = list(item.chapters) + item.description.splitlines()
    for ch in candidates:
        m = chapter_ts_re.search(ch)
        if m:
            hrs = int(m.group(1) or 0)
            mins = int(m.group(2))
            secs = int(m.group(3))
            start = float(hrs * 3600 + mins * 60 + secs)
            return (start, start + 30.0)
    if item.duration_seconds and item.duration_seconds <= 40.0:
        return (0.0, float(item.duration_seconds))
    return (0.0, 35.0)


def parse_youtube_rss(xml_text: str, channel_url: str = "") -> list[RawFeedItem]:
    """Parse a public YouTube channel Atom RSS feed into ``RawFeedItem`` objects."""
    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
        "media": "http://search.yahoo.com/mrss/",
    }
    root = ET.fromstring(xml_text)
    channel_title = sanitize_untrusted_text(root.findtext("atom:title", default="", namespaces=ns))
    items: list[RawFeedItem] = []

    for entry in root.findall("atom:entry", ns):
        video_id = entry.findtext("yt:videoId", default="", namespaces=ns).strip()
        title = sanitize_untrusted_text(entry.findtext("atom:title", default="", namespaces=ns))
        link_el = entry.find("atom:link", ns)
        href = link_el.attrib.get("href", "") if link_el is not None else ""
        if not href and video_id:
            href = f"https://www.youtube.com/watch?v={video_id}"
        pub_raw = entry.findtext("atom:published", default="", namespaces=ns)
        try:
            pub_dt = datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
        except ValueError:
            pub_dt = datetime.now(timezone.utc)

        desc = ""
        views = 0
        media_group = entry.find("media:group", ns)
        if media_group is not None:
            desc = sanitize_untrusted_text(
                media_group.findtext("media:description", default="", namespaces=ns),
                max_len=1000,
            )
            comm = media_group.find("media:community", ns)
            if comm is not None:
                stats = comm.find("media:statistics", ns)
                if stats is not None:
                    try:
                        views = int(stats.attrib.get("views", "0"))
                    except ValueError:
                        views = 0

        items.append(
            RawFeedItem(
                platform="youtube_rss",
                item_id=video_id or href,
                source_url=href,
                creator_name=channel_title or "Unknown YouTube Creator",
                creator_channel_url=channel_url,
                title=title,
                description=desc,
                view_count=views,
                published_at=pub_dt,
            )
        )
    return items


class YouTubeScout:
    """Monitors YouTube RSS feeds (free) and optional YouTube Data API v3 search."""

    def __init__(
        self,
        fetcher: HttpFetcher | None = None,
        api_key: str | None = None,
    ) -> None:
        self.fetcher = fetcher or UrllibFetcher()
        self.api_key = api_key if api_key is not None else os.getenv("YOUTUBE_API_KEY", "")

    def fetch_channel_rss(self, channel_id: str) -> list[RawFeedItem]:
        url = f"https://www.youtube.com/feeds/videos.xml?channel_id={urllib.parse.quote(channel_id)}"
        xml_text = self.fetcher.get_text(url)
        return parse_youtube_rss(
            xml_text, channel_url=f"https://www.youtube.com/channel/{channel_id}"
        )

    def search_data_api_v3(
        self, query: str = "GTA VI", max_results: int = 10
    ) -> list[RawFeedItem]:
        """Optional free-tier YouTube Data API v3 search."""
        if not self.api_key:
            return []
        params = urllib.parse.urlencode(
            {
                "part": "snippet",
                "q": query,
                "type": "video",
                "order": "viewCount",
                "maxResults": max_results,
                "key": self.api_key,
            }
        )
        url = f"https://www.googleapis.com/youtube/v3/search?{params}"
        payload = json.loads(self.fetcher.get_text(url))
        items: list[RawFeedItem] = []
        for row in payload.get("items") or []:
            vid = (row.get("id") or {}).get("videoId") or ""
            snip = row.get("snippet") or {}
            pub_raw = snip.get("publishedAt") or ""
            try:
                pub_dt = datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
            except ValueError:
                pub_dt = datetime.now(timezone.utc)
            items.append(
                RawFeedItem(
                    platform="youtube_api_v3",
                    item_id=vid,
                    source_url=f"https://www.youtube.com/watch?v={vid}",
                    creator_name=sanitize_untrusted_text(snip.get("channelTitle")),
                    creator_channel_url=f"https://www.youtube.com/channel/{snip.get('channelId', '')}",
                    title=sanitize_untrusted_text(snip.get("title")),
                    description=sanitize_untrusted_text(snip.get("description"), max_len=1000),
                    published_at=pub_dt,
                )
            )
        return items


class TwitchHelixScout:
    """Monitors Twitch Helix API (Top Clips / Stream Markers) using free API client credentials."""

    def __init__(
        self,
        fetcher: HttpFetcher | None = None,
        client_id: str | None = None,
        bearer_token: str | None = None,
    ) -> None:
        self.fetcher = fetcher or UrllibFetcher()
        self.client_id = client_id if client_id is not None else os.getenv("TWITCH_CLIENT_ID", "")
        self.bearer_token = bearer_token if bearer_token is not None else os.getenv("TWITCH_ACCESS_TOKEN", "")

    def fetch_top_clips(
        self, game_id: str, first: int = 20
    ) -> list[RawFeedItem]:
        if not self.client_id or not self.bearer_token:
            return []
        url = f"https://api.twitch.tv/helix/clips?{urllib.parse.urlencode({'game_id': game_id, 'first': first})}"
        headers = {
            "Client-Id": self.client_id,
            "Authorization": f"Bearer {self.bearer_token}",
        }
        payload = json.loads(self.fetcher.get_text(url, headers=headers))
        items: list[RawFeedItem] = []
        for clip in payload.get("data") or []:
            created_raw = clip.get("created_at") or ""
            try:
                pub_dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
            except ValueError:
                pub_dt = datetime.now(timezone.utc)
            broadcaster = sanitize_untrusted_text(clip.get("broadcaster_name"))
            items.append(
                RawFeedItem(
                    platform="twitch_helix_clips",
                    item_id=str(clip.get("id") or ""),
                    source_url=str(clip.get("url") or ""),
                    creator_name=broadcaster,
                    creator_channel_url=f"https://www.twitch.tv/{broadcaster.lower()}",
                    title=sanitize_untrusted_text(clip.get("title")),
                    view_count=int(clip.get("view_count") or 0),
                    published_at=pub_dt,
                    duration_seconds=float(clip.get("duration") or 30.0),
                    language_spoken=str(clip.get("language") or "en"),
                )
            )
        return items


def scout_items(
    items: list[RawFeedItem],
    keywords: tuple[str, ...] = DEFAULT_GTA6_KEYWORDS,
    spike_multiplier_threshold: float = 2.0,
    min_score: float = 0.0,
    now: datetime | None = None,
) -> list[ScoutedDiscovery]:
    """Filter, score, and rank raw feed items into candidate proposals.

    Respects ``config/do_not_post.csv`` at discovery time so blacklisted
    creators never enter the candidate queue.
    """
    opt_outs = load_opt_out_list()
    discoveries: list[ScoutedDiscovery] = []

    for item in items:
        if find_opt_out_match(item.creator_name, item.creator_channel_url, opt_outs):
            continue

        matched = match_keywords(item, keywords=keywords)
        if not matched:
            continue

        velocity, multiplier = calculate_view_velocity(item, now=now)
        is_spike = multiplier >= spike_multiplier_threshold
        category = infer_category(item)
        score = len(matched) * 1.5 + min(multiplier, 10.0) + (2.0 if is_spike else 0.0)
        if score < min_score:
            continue

        source_type = "official_rockstar" if item.is_official_rockstar else "creator_clip"
        discoveries.append(
            ScoutedDiscovery(
                platform=item.platform,
                source_type=source_type,
                source_url=item.source_url,
                creator_name=item.creator_name,
                creator_channel_url=item.creator_channel_url,
                topic_summary=item.title,
                category=category,
                matched_keywords=matched,
                view_velocity_per_hour=round(velocity, 2),
                velocity_multiplier=round(multiplier, 2),
                is_velocity_spike=is_spike,
                suggested_window=suggest_excerpt_window(item),
                language_spoken=item.language_spoken,
                scout_score=round(score, 2),
            )
        )

    discoveries.sort(key=lambda d: d.scout_score, reverse=True)
    return discoveries
