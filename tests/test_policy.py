"""Policy loader, universal safe-zone, series template, and governance tests."""

import pytest

from src import paths
from src.paths import config_path
from src.policy import (
    PolicyError,
    VALID_CATEGORIES,
    get_removal_contact_email,
    load_policy,
    load_series_templates,
    resolve_category,
    tightest_platform,
    universal_safe_zone,
)

MINIMAL_PLATFORMS = (
    "youtube_shorts:\n  max_duration_seconds: 60\n  resolution: [1080, 1920]\n"
)


def write_config(tmp_path, blocked_body: str) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "blocked_content.yaml").write_text(blocked_body, encoding="utf-8")
    (config_dir / "platform_rules.yaml").write_text(
        MINIMAL_PLATFORMS, encoding="utf-8"
    )


def test_loads_shipped_policy():
    policy = load_policy()
    assert policy.limits.max_excerpt_seconds == 40.0
    assert policy.limits.max_cutscene_ratio == pytest.approx(0.20)


def test_loads_every_platform():
    policy = load_policy()
    assert set(policy.platforms) == {
        "youtube_shorts",
        "tiktok",
        "instagram_reels",
        "snapchat_spotlight",
    }


def test_universal_safe_zone_is_strictest_union():
    policy = load_policy()
    master = universal_safe_zone(policy)
    assert master.width == 1080
    assert master.height == 1920
    assert master.max_duration_seconds == 60.0
    assert master.top_safe_pct == 15.0
    assert master.bottom_safe_pct == 22.0
    assert master.right_safe_pct == 15.0


def test_governance_locks_loaded():
    policy = load_policy()
    assert policy.governance.commercial_use is False
    assert policy.governance.take2_outreach_required is False
    assert policy.governance.take2_outreach_status == "parked_operating_under_published_policy"
    assert policy.governance.removal_contact_email == "beeecherbeecher@gmail.com"
    assert policy.governance.takedown_sla_hours == 24


def test_removal_contact_email_env_override(monkeypatch):
    monkeypatch.setenv("REMOVAL_CONTACT_EMAIL", "custom@example.com")
    assert get_removal_contact_email() == "custom@example.com"


def test_platform_resolution_is_vertical():
    policy = load_policy()
    for spec in policy.platforms.values():
        assert spec.height > spec.width
        assert spec.top_safe_pct > 0


def test_tightest_platform_is_the_shortest_cap():
    policy = load_policy()
    tightest = tightest_platform(policy)
    shortest = min(p.max_duration_seconds for p in policy.platforms.values())
    assert tightest.max_duration_seconds == shortest


def test_hard_blocked_traits_are_loaded_from_config():
    policy = load_policy()
    assert "leaks_unreleased_builds" in policy.hard_blocked_traits
    assert "cheats_mods_exploits" in policy.hard_blocked_traits


def test_all_five_series_templates_loaded():
    templates = load_series_templates()
    assert set(templates) == set(VALID_CATEGORIES)
    assert templates["new_discovery"].hook_banner_required is True
    assert templates["funny_moment"].hook_end_seconds <= 3.0
    assert resolve_category("new_find") == "new_discovery"
    assert resolve_category("what_changed") == "patch_change"


def test_missing_config_is_a_hard_error(tmp_path, monkeypatch):
    monkeypatch.setenv(paths.ROOT_ENV_VAR, str(tmp_path))
    with pytest.raises(PolicyError, match="missing"):
        load_policy()


def test_inconsistent_limits_are_rejected(tmp_path, monkeypatch):
    write_config(
        tmp_path,
        "hard_blocked_categories:\n  - leaks_unreleased_builds\n"
        "runtime_constraints:\n  max_excerpt_duration_seconds: 0\n"
        "  max_cutscene_percentage: 20\n",
    )
    monkeypatch.setenv(paths.ROOT_ENV_VAR, str(tmp_path))
    with pytest.raises(PolicyError, match="must be positive"):
        load_policy()


def test_unknown_blocked_trait_is_rejected(tmp_path, monkeypatch):
    write_config(
        tmp_path,
        "hard_blocked_categories:\n  - typo_entry\n"
        "runtime_constraints:\n  max_excerpt_duration_seconds: 40\n"
        "  max_cutscene_percentage: 20\n",
    )
    monkeypatch.setenv(paths.ROOT_ENV_VAR, str(tmp_path))
    with pytest.raises(PolicyError, match="unrecognised"):
        load_policy()


def test_categories_are_the_documented_five():
    assert len(VALID_CATEGORIES) == 5
    assert set(VALID_CATEGORIES) == {
        "new_discovery",
        "fast_guide",
        "patch_change",
        "funny_moment",
        "other_useful",
    }


def test_shipped_config_files_exist():
    assert config_path("blocked_content.yaml").is_file()
    assert config_path("platform_rules.yaml").is_file()
    assert config_path("series_templates.yaml").is_file()
    assert config_path("glossary_ar.yaml").is_file()
    assert config_path("do_not_post.csv").is_file()
