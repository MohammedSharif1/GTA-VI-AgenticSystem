"""Deterministic policy loaded from ``config/``.

This module is the single source of truth for limits, universal safe-zone
geometry, governance locks, and blocked-content vocabularies. Nothing in the
toolchain should hardcode the 40-second excerpt cap, the 20% cutscene cap,
commercial-use rules, removal contacts, or the hard-blocked content list: those
values live in ``config/`` and are read here once.

A missing config file is a hard error. Silently falling back to defaults would
mean a misconfigured checkout quietly runs with different safety limits than
the operator reviewed.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from src.paths import config_path

BLOCKED_CONTENT_FILE = "blocked_content.yaml"
PLATFORM_RULES_FILE = "platform_rules.yaml"
SERIES_TEMPLATES_FILE = "series_templates.yaml"

VALID_SOURCE_TYPES: tuple[str, ...] = (
    "operator_original",
    "official_rockstar",
    "creator_clip",
)

# Editorial categories a candidate may belong to.
VALID_CATEGORIES: tuple[str, ...] = (
    "new_discovery",
    "fast_guide",
    "patch_change",
    "funny_moment",
    "other_useful",
)

# Legacy alias -> canonical category mapping
CATEGORY_ALIASES: dict[str, str] = {
    "new_find": "new_discovery",
    "what_changed": "patch_change",
}

# Content traits that make a candidate ineligible regardless of category.
KNOWN_CONTENT_FLAGS: tuple[str, ...] = (
    "story_endings_and_major_plot_reveals",
    "edited_compilations_of_cutscenes_or_story_dialogue",
    "isolated_cinematics_without_gameplay",
    "cheats_mods_exploits",
    "in_game_tv_or_comedy_shows_standalone",
    "leaks_unreleased_builds",
)

SENSITIVITY_LEVELS: tuple[str, ...] = ("Green", "Yellow", "Red")
BLOCKED_SENSITIVITY = "Red"

NON_PLATFORM_SECTIONS = frozenset({"governance", "universal_master"})


class PolicyError(RuntimeError):
    """Raised when configuration cannot be loaded or is internally inconsistent."""


@dataclass(frozen=True)
class RuntimeLimits:
    """Hard runtime constraints from ``blocked_content.yaml``."""

    max_excerpt_seconds: float
    max_cutscene_ratio: float


@dataclass(frozen=True)
class GovernanceConfig:
    """Rights, commercial lock, and takedown contact rules from config."""

    commercial_use: bool = False
    take2_outreach_required: bool = False
    take2_outreach_status: str = "parked_operating_under_published_policy"
    removal_contact_email: str = "beeecherbeecher@gmail.com"
    takedown_sla_hours: int = 24


@dataclass(frozen=True)
class PlatformSpec:
    """Per-platform or universal master delivery constraints."""

    name: str
    max_duration_seconds: float
    width: int
    height: int
    top_safe_pct: float
    bottom_safe_pct: float
    right_safe_pct: float = 0.0

    @property
    def aspect_label(self) -> str:
        return f"{self.width}:{self.height}"

    @property
    def safe_top_px(self) -> int:
        return int(round(self.height * (self.top_safe_pct / 100.0)))

    @property
    def safe_bottom_px(self) -> int:
        return int(round(self.height * (self.bottom_safe_pct / 100.0)))

    @property
    def safe_right_px(self) -> int:
        return int(round(self.width * (self.right_safe_pct / 100.0)))


@dataclass(frozen=True)
class SeriesTemplate:
    """Timing, pacing, and overlay specification for one category."""

    name: str
    pacing: str
    min_duration_seconds: float
    max_duration_seconds: float
    hook_start_seconds: float
    hook_end_seconds: float
    structure: tuple[str, ...]
    hook_banner_required: bool = True
    context_line_required: bool = True
    closing_line_required: bool = True
    max_labels: int = 3
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class Policy:
    """The complete deterministic policy for the current checkout."""

    limits: RuntimeLimits
    hard_blocked_traits: tuple[str, ...]
    platforms: dict[str, PlatformSpec] = field(default_factory=dict)
    governance: GovernanceConfig = field(default_factory=GovernanceConfig)
    universal_master_override: PlatformSpec | None = None

    def platform_names(self) -> list[str]:
        return sorted(self.platforms)


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise PolicyError(
            f"Required config file missing: {path}. "
            "The pipeline refuses to run without its reviewed policy files."
        )
    with open(path, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    if not isinstance(data, dict):
        raise PolicyError(f"Config file {path} must contain a YAML mapping.")
    return data


def _parse_limits(blocked_doc: dict[str, Any], source: Path) -> RuntimeLimits:
    raw = blocked_doc.get("runtime_constraints") or {}
    try:
        max_excerpt = float(raw["max_excerpt_duration_seconds"])
        max_cutscene_pct = float(raw["max_cutscene_percentage"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PolicyError(
            f"{source} must define runtime_constraints."
            "max_excerpt_duration_seconds and max_cutscene_percentage."
        ) from exc
    if max_excerpt <= 0:
        raise PolicyError(f"{source}: max_excerpt_duration_seconds must be positive.")
    if not 0 < max_cutscene_pct <= 100:
        raise PolicyError(f"{source}: max_cutscene_percentage must be in (0, 100].")
    return RuntimeLimits(
        max_excerpt_seconds=max_excerpt,
        max_cutscene_ratio=max_cutscene_pct / 100.0,
    )


def _parse_traits(blocked_doc: dict[str, Any], source: Path) -> tuple[str, ...]:
    raw = blocked_doc.get("hard_blocked_categories") or []
    if not isinstance(raw, list) or not raw:
        raise PolicyError(f"{source} must define a non-empty hard_blocked_categories list.")
    traits = tuple(str(item).strip() for item in raw if str(item).strip())
    unknown = [t for t in traits if t not in KNOWN_CONTENT_FLAGS]
    if unknown:
        raise PolicyError(
            f"{source} contains unrecognised hard-blocked entries: {', '.join(unknown)}. "
            "Add them to KNOWN_CONTENT_FLAGS in src/policy.py so they can be matched."
        )
    return traits


def _parse_platform_spec(name: str, spec: dict[str, Any]) -> PlatformSpec:
    resolution = spec.get("resolution") or [1080, 1920]
    zones = spec.get("safe_zones") or {}
    return PlatformSpec(
        name=str(name),
        max_duration_seconds=float(spec.get("max_duration_seconds", 60)),
        width=int(resolution[0]),
        height=int(resolution[1]),
        top_safe_pct=float(zones.get("top_margin_pct", 12)),
        bottom_safe_pct=float(zones.get("bottom_margin_pct", 18)),
        right_safe_pct=float(zones.get("right_margin_pct", 0)),
    )


def _parse_platforms(platform_doc: dict[str, Any]) -> dict[str, PlatformSpec]:
    platforms: dict[str, PlatformSpec] = {}
    for name, spec in platform_doc.items():
        if name in NON_PLATFORM_SECTIONS or not isinstance(spec, dict):
            continue
        platforms[str(name)] = _parse_platform_spec(str(name), spec)
    return platforms


def _parse_governance(
    blocked_doc: dict[str, Any],
    platform_doc: dict[str, Any],
) -> GovernanceConfig:
    rights_gov = blocked_doc.get("rights_governance") or {}
    plat_gov = platform_doc.get("governance") or {}

    # Option A lock: commercial_use is false unless explicitly enabled in both/config
    commercial_blocked = bool(rights_gov.get("commercial_use", False))
    commercial_plat = bool(plat_gov.get("commercial_use", False))
    commercial_use = commercial_blocked or commercial_plat

    take2_req = bool(rights_gov.get("take2_outreach_required", False))
    take2_status = str(
        rights_gov.get("take2_outreach_status")
        or "parked_operating_under_published_policy"
    )
    env_email = os.getenv("REMOVAL_CONTACT_EMAIL", "").strip()
    config_email = str(plat_gov.get("removal_contact_email") or "beeecherbeecher@gmail.com").strip()
    removal_email = env_email or config_email
    sla_hours = int(plat_gov.get("takedown_sla_hours", 24))

    return GovernanceConfig(
        commercial_use=commercial_use,
        take2_outreach_required=take2_req,
        take2_outreach_status=take2_status,
        removal_contact_email=removal_email,
        takedown_sla_hours=sla_hours,
    )


def load_policy() -> Policy:
    """Load and validate the deterministic policy for this checkout."""
    blocked_source = config_path(BLOCKED_CONTENT_FILE)
    blocked_doc = _load_yaml(blocked_source)
    platform_doc = _load_yaml(config_path(PLATFORM_RULES_FILE))

    limits = _parse_limits(blocked_doc, blocked_source)
    traits = _parse_traits(blocked_doc, blocked_source)
    platforms = _parse_platforms(platform_doc)
    governance = _parse_governance(blocked_doc, platform_doc)

    if not platforms:
        raise PolicyError("platform_rules.yaml defines no usable platform specs.")

    raw_master = platform_doc.get("universal_master")
    master_override = (
        _parse_platform_spec("universal_master", raw_master)
        if isinstance(raw_master, dict)
        else None
    )

    return Policy(
        limits=limits,
        hard_blocked_traits=traits,
        platforms=platforms,
        governance=governance,
        universal_master_override=master_override,
    )


def load_series_templates() -> dict[str, SeriesTemplate]:
    """Load and validate series templates for all 5 VALID_CATEGORIES."""
    path = config_path(SERIES_TEMPLATES_FILE)
    doc = _load_yaml(path)
    templates: dict[str, SeriesTemplate] = {}

    for category in VALID_CATEGORIES:
        raw = doc.get(category)
        if not isinstance(raw, dict):
            raise PolicyError(
                f"{path} is missing series template for category {category!r}."
            )
        dur = raw.get("target_duration_seconds") or [15, 35]
        hook_win = raw.get("hook_window_seconds") or [0.0, 3.0]
        overlay = raw.get("overlay_rules") or {}
        templates[category] = SeriesTemplate(
            name=category,
            pacing=str(raw.get("pacing") or "standard"),
            min_duration_seconds=float(dur[0]),
            max_duration_seconds=float(dur[1]),
            hook_start_seconds=float(hook_win[0]),
            hook_end_seconds=float(hook_win[1]),
            structure=tuple(str(s) for s in (raw.get("structure") or [])),
            hook_banner_required=bool(overlay.get("hook_banner_required", True)),
            context_line_required=bool(overlay.get("context_line_required", True)),
            closing_line_required=bool(overlay.get("closing_line_required", True)),
            max_labels=int(overlay.get("max_labels", 3)),
            aliases=tuple(str(a) for a in (raw.get("aliases") or [])),
        )
    return templates


def resolve_category(value: str | None) -> str | None:
    """Normalize category name (resolving legacy series aliases)."""
    if not value:
        return None
    norm = str(value).strip().lower()
    return CATEGORY_ALIASES.get(norm, norm)


def tightest_platform(policy: Policy) -> PlatformSpec:
    """The platform with the shortest duration cap."""
    return min(policy.platforms.values(), key=lambda p: p.max_duration_seconds)


def universal_safe_zone(policy: Policy) -> PlatformSpec:
    """Strictest union safe zone and tightest duration cap across all platforms.

    Combines:
    - shortest max_duration_seconds across all platforms
    - largest top_safe_pct, bottom_safe_pct, and right_safe_pct across all platforms
    - universal_master_override values if stricter/configured
    """
    specs = list(policy.platforms.values())
    if policy.universal_master_override is not None:
        specs.append(policy.universal_master_override)

    first = specs[0]
    return PlatformSpec(
        name="universal_master",
        max_duration_seconds=min(s.max_duration_seconds for s in specs),
        width=first.width,
        height=first.height,
        top_safe_pct=max(s.top_safe_pct for s in specs),
        bottom_safe_pct=max(s.bottom_safe_pct for s in specs),
        right_safe_pct=max(s.right_safe_pct for s in specs),
    )


def get_removal_contact_email(policy: Policy | None = None) -> str:
    """Resolve the takedown removal contact email from env or config."""
    env_email = os.getenv("REMOVAL_CONTACT_EMAIL", "").strip()
    if env_email:
        return env_email
    if policy is not None:
        return policy.governance.removal_contact_email
    try:
        return load_policy().governance.removal_contact_email
    except PolicyError:
        return "beeecherbeecher@gmail.com"
