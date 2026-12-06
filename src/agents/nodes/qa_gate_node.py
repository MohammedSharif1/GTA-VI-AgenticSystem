"""QA gate node: runs dual-variant QA, handles retries, and transitions to qa_passed."""

from src.agents.state import AgentState, set_current_node, update_state_timestamp, increment_retry
from src.qa import run_dual_variant_qa
from src.db import SqliteCandidateRepository, LifecycleError
from src.gates import validate_publish_gates, GateValidationError
from src.agents.utils import classify_qa_failures


def qa_gate_node(state: AgentState) -> AgentState:
    """
    Run run_dual_variant_qa() on both _en.mp4 and _ar.mp4.
    If QA fails on safe zones, duration, or missing streams:
      - Increment retry_count
      - Route back to editor_node or localization_node (up to 2 retries)
    Once passed:
      - Transition SQLite status to qa_passed
      - Set publish_clearance=False (human-in-the-loop checkpoint)
    """
    candidate_id = state["candidate_id"]
    output_en = state.get("output_en_path")
    output_ar = state.get("output_ar_path")
    editor_result = state.get("editor_result", {})
    audio_result = state.get("audio_result", {})
    repo = SqliteCandidateRepository()

    if not output_en or not output_ar:
        state = dict(state)
        state["qa_result"] = {"passed": False, "failures": [{"check": "outputs_missing", "detail": "EN or AR output not produced"}]}
        state["last_error"] = "Missing output files for QA"
        state = set_current_node(state, "complete")
        return update_state_timestamp(state)

    # Run dual-variant QA using master geometry from editor_result
    master_width = editor_result.get("width", 1080)
    master_height = editor_result.get("height", 1920)
    top_safe = editor_result.get("top_safe_pct", 15.0)
    bottom_safe = editor_result.get("bottom_safe_pct", 22.0)
    right_safe = editor_result.get("right_safe_pct", 15.0)
    expect_audio = audio_result.get("expect_audio_stream", True)

    qa_en, qa_ar = run_dual_variant_qa(
        output_en,
        output_ar,
        expected_width=master_width,
        expected_height=master_height,
        max_duration_seconds=60.0,
        expect_audio=expect_audio,
        frame_budget_seconds=40.0,
        top_safe_pct=top_safe,
        bottom_safe_pct=bottom_safe,
        right_safe_pct=right_safe,
    )

    qa_passed = qa_en.passed and qa_ar.passed

    failures = []
    if not qa_en.passed:
        for f in qa_en.failures:
            failures.append({"check": f.name, "detail": f.detail, "variant": "en"})
    if not qa_ar.passed:
        for f in qa_ar.failures:
            failures.append({"check": f.name, "detail": f.detail, "variant": "ar"})

    state = dict(state)
    state["qa_result"] = {
        "passed": qa_passed,
        "failures": failures,
        "qa_en_passed": qa_en.passed,
        "qa_ar_passed": qa_ar.passed,
    }

    if qa_passed:
        # QA passed - transition to qa_passed with human checkpoint
        try:
            repo.record_render_outputs(
                candidate_id=candidate_id,
                output_en=output_en,
                output_ar=output_ar,
                audio_strategy=state.get("audio_strategy") or "unknown",
                qa_passed=True,
            )
            # Status will be set to qa_passed by record_render_outputs
            # Ensure publish_clearance=False (human checkpoint)
            repo.transition_status(candidate_id, "qa_passed", actor="qa_gate", note="Dual-variant QA passed; awaiting human approval")
        except LifecycleError as exc:
            state["last_error"] = f"DB transition failed: {exc}"

        state = set_current_node(state, "complete")
        return update_state_timestamp(state)

    # QA failed - check retry count
    retry_count = state["retry_count"]
    max_retries = state["max_retries"]

    if retry_count >= max_retries:
        # Max retries exceeded - transition to qa_failed
        try:
            repo.record_render_outputs(
                candidate_id=candidate_id,
                output_en=output_en,
                output_ar=output_ar,
                audio_strategy=state.get("audio_strategy") or "unknown",
                qa_passed=False,
            )
            repo.transition_status(candidate_id, "qa_failed", actor="qa_gate", note=f"QA failed after {max_retries} retries: {failures}")
        except LifecycleError:
            pass

        state["last_error"] = f"QA failed after {max_retries} retries"
        state = set_current_node(state, "complete")
        return update_state_timestamp(state)

    # Increment retry and prepare for retry
    state = increment_retry(state)

    # Classify failures to determine retry target
    # We'll use the route_after_qa function in utils to decide
    # For now, store classification in state for routing
    classification = classify_qa_failures(qa_en if not qa_en.passed else qa_ar)
    state["qa_result"]["classification"] = classification

    # Route decision will be made by graph router (route_after_qa)
    state = set_current_node(state, "qa_gate_node")  # Will be routed by graph
    return update_state_timestamp(state)