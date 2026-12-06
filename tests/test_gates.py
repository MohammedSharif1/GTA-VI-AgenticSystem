"""Deterministic gate tests covering Decisions 1, 6, 8, 9, 10."""

import pytest

from src.gates import (
    GateValidationError,
    validate_hook_gates,
    validate_job_gates,
    validate_publish_gates,
)


def base_job(**overrides):
    job = {
        "id": "test_01",
        "source_type": "creator_clip",
        "source_url": "https://example.com/clip",
        "creator_name": "FriendlyGamer",
        "start_time": 10.0,
        "end_time": 35.0,
        "sensitivity": "Green",
        "cutscene_seconds": 2.0,
        "category": "new_discovery",
        "hook_text_en": "HIDDEN CAVE FIND",
        "hook_text_ar": "اكتشاف كهف مخفي",
        "commercial_use": False,
    }
    job.update(overrides)
    return job


def test_valid_job_passes(sandbox):
    report = validate_job_gates(base_job())
    assert "required_fields_present" in report.passed
    assert "duration_within_limit" in report.passed
    assert "creator_opt_out_clear" in report.passed
    assert "non_commercial_locked" in report.passed


def test_creator_clip_pending_permission_warns_without_blocking(sandbox):
    report = validate_job_gates(base_job(human_approved=False, permission_proof_uri=None))
    assert any("permission_proof_uri" in w for w in report.warnings)
    assert any("human_approved=True" in w for w in report.warnings)


def test_operator_original_bypasses_creator_checks_and_url(sandbox):
    job = base_job(
        source_type="operator_original",
        source_url="",
        creator_name="",
    )
    report = validate_job_gates(job)
    assert "source_type_operator_original_clear" in report.passed


def test_official_rockstar_bypasses_opt_out_and_permission(sandbox):
    job = base_job(
        source_type="official_rockstar",
        creator_name="ExampleCreator",  # Even if creator name overlaps opt-out, official bypasses
        human_approved=False,
    )
    report = validate_job_gates(job)
    assert "source_type_official_rockstar_clear" in report.passed


def test_publish_gate_blocks_pending_creator_clip(sandbox):
    with pytest.raises(GateValidationError, match="human_approved=True"):
        validate_publish_gates(base_job(human_approved=False, qa_passed=True))


def test_publish_gate_allows_approved_qa_passed_creator_clip(sandbox):
    report = validate_publish_gates(base_job(human_approved=True, qa_passed=True))
    assert "publish_clearance_verified" in report.passed


def test_publish_gate_allows_official_rockstar_after_qa(sandbox):
    report = validate_publish_gates(
        base_job(source_type="official_rockstar", human_approved=False, qa_passed=True)
    )
    assert "publish_clearance_verified" in report.passed


def test_commercial_use_true_is_hard_blocked(sandbox):
    with pytest.raises(GateValidationError, match="commercial_use=True is blocked"):
        validate_job_gates(base_job(commercial_use=True))


def test_missing_channel_url_does_not_match_opt_out(sandbox):
    job = base_job()
    assert "creator_channel_url" not in job
    report = validate_job_gates(job)
    assert "creator_opt_out_clear" in report.passed


def test_empty_channel_url_with_other_creator_is_clear(sandbox):
    report = validate_job_gates(base_job(creator_channel_url=""))
    assert "creator_opt_out_clear" in report.passed


def test_excessive_duration_fails(sandbox):
    with pytest.raises(GateValidationError) as excinfo:
        validate_job_gates(base_job(start_time=0.0, end_time=45.0))
    assert "40s" in str(excinfo.value)


def test_duration_at_limit_passes(sandbox):
    report = validate_job_gates(base_job(start_time=0.0, end_time=40.0))
    assert "duration_within_limit" in report.passed


def test_reversed_window_fails(sandbox):
    with pytest.raises(GateValidationError, match="must be after"):
        validate_job_gates(base_job(start_time=20.0, end_time=10.0))


def test_non_numeric_timing_fails(sandbox):
    with pytest.raises(GateValidationError, match="must be a number of seconds"):
        validate_job_gates(base_job(start_time="fourteen", end_time=42.0))


def test_red_sensitivity_fails(sandbox):
    with pytest.raises(GateValidationError, match="Red"):
        validate_job_gates(base_job(sensitivity="Red"))


def test_unknown_sensitivity_fails(sandbox):
    with pytest.raises(GateValidationError, match="Unknown sensitivity"):
        validate_job_gates(base_job(sensitivity="Orange"))


def test_opt_out_creator_name_fails(sandbox):
    with pytest.raises(GateValidationError, match="do-not-post list"):
        validate_job_gates(base_job(creator_name="ExampleCreator"))


def test_opt_out_channel_url_fails(sandbox):
    with pytest.raises(GateValidationError, match="do-not-post list"):
        validate_job_gates(
            base_job(creator_channel_url="https://youtube.com/@example")
        )


def test_opt_out_handle_in_url_fails(sandbox):
    with pytest.raises(GateValidationError, match="do-not-post list"):
        validate_job_gates(
            base_job(
                creator_name="SomeoneElse",
                creator_channel_url="https://tiktok.com/@example_tt",
            )
        )


def test_claim_without_evidence_fails(sandbox):
    with pytest.raises(GateValidationError, match="evidence"):
        validate_job_gates(base_job(claim_text="Secret tunnel unlocks jetpack"))


def test_claim_with_structured_evidence_passes(sandbox):
    report = validate_job_gates(
        base_job(
            claim_text="Secret tunnel unlocks jetpack",
            evidence=[
                {
                    "id": "EVD-1",
                    "url": "https://support.rockstargames.com/articles/x",
                    "note": "Official support post",
                    "game_version": "1.00",
                }
            ],
        )
    )
    assert "claim_evidence_aligned" in report.passed


def test_claim_with_legacy_evidence_link_passes(sandbox):
    report = validate_job_gates(
        base_job(
            claim_text="Secret tunnel unlocks jetpack",
            evidence_link="https://support.rockstargames.com/articles/x",
        )
    )
    assert "claim_evidence_aligned" in report.passed


@pytest.mark.parametrize(
    "trait",
    [
        "leaks_unreleased_builds",
        "cheats_mods_exploits",
        "isolated_cinematics_without_gameplay",
        "story_endings_and_major_plot_reveals",
    ],
)
def test_hard_blocked_traits_fail(sandbox, trait):
    with pytest.raises(GateValidationError, match="hard-blocked"):
        validate_job_gates(base_job(content_flags=[trait]))


def test_cutscene_ratio_above_limit_fails(sandbox):
    with pytest.raises(GateValidationError, match="(?i)cutscene"):
        validate_job_gates(
            base_job(start_time=0.0, end_time=10.0, cutscene_seconds=3.0)
        )


def test_cutscene_ratio_at_limit_passes(sandbox):
    report = validate_job_gates(
        base_job(start_time=0.0, end_time=10.0, cutscene_seconds=2.0)
    )
    assert "cutscene_ratio_valid" in report.passed


def test_audible_music_warns_but_does_not_block(sandbox):
    report = validate_job_gates(base_job(licensed_music_audible=True))
    assert any("R10" in warning for warning in report.warnings)


def test_legacy_music_field_is_honoured(sandbox):
    report = validate_job_gates(base_job(licensed_music_present=True))
    assert any("R10" in warning for warning in report.warnings)


def test_unknown_category_fails(sandbox):
    with pytest.raises(GateValidationError, match="Unknown category"):
        validate_job_gates(base_job(category="best_of_compilation"))


def test_legacy_series_alias_passes(sandbox):
    report = validate_job_gates(base_job(category="new_find"))
    assert "category_valid" in report.passed


def test_hook_gates_require_both_en_and_ar():
    with pytest.raises(GateValidationError, match="hook_text_ar"):
        validate_hook_gates({"hook_text_en": "LOOK AT THIS"})


def test_unknown_platform_fails(sandbox):
    with pytest.raises(GateValidationError, match="Unknown target platform"):
        validate_job_gates(base_job(platforms=["myspace"]))


def test_known_platforms_pass(sandbox):
    report = validate_job_gates(base_job(platforms=["youtube_shorts", "tiktok"]))
    assert "platforms_known" in report.passed


def test_all_failures_reported_together(sandbox):
    with pytest.raises(GateValidationError) as excinfo:
        validate_job_gates(
            base_job(
                sensitivity="Red",
                start_time=0.0,
                end_time=90.0,
                claim_text="Unverified claim",
            )
        )
    assert len(excinfo.value.failures) >= 3


def test_non_mapping_job_fails():
    with pytest.raises(GateValidationError, match="must be a mapping"):
        validate_job_gates(["not", "a", "job"])  # type: ignore[arg-type]
