"""Gate check node: validates job against deterministic gates (gates.py)."""

from src.agents.state import AgentState, set_current_node, update_state_timestamp
from src.gates import validate_job_gates, GateValidationError
from src.db import SqliteCandidateRepository, LifecycleError


def gate_check_node(state: AgentState) -> AgentState:
    """
    Call validate_job_gates(job) with require_hooks=False.
    Hard failures -> status=blocked, halt.
    Soft warnings -> log, continue.
    """
    job = state["job"]
    candidate_id = state["candidate_id"]
    repo = SqliteCandidateRepository()

    try:
        # Validate gates without requiring hooks (hooks generated later by hook_script_node)
        report = validate_job_gates(job, require_hooks=False)

        state = dict(state)
        state["gates_passed"] = True
        state["job"] = job  # Job may have been enriched by gates

        # Store warnings in job for telemetry
        if report.warnings:
            job["gate_warnings"] = report.warnings

        # Update candidate status to triaged (or keep current if already past)
        candidate = repo.get_candidate(candidate_id)
        if candidate and candidate["status"] in ("triaged", "needs_review"):
            repo.transition_status(candidate_id, "triaged", actor="gate_check", note="Gates passed")

        state = set_current_node(state, "ingestion_check_node")
        return update_state_timestamp(state)

    except GateValidationError as exc:
        # Hard failure - transition to blocked
        state = dict(state)
        state["gates_passed"] = False
        state["last_error"] = "; ".join(exc.failures)

        # Update SQLite status to blocked
        try:
            repo.transition_status(candidate_id, "blocked", actor="gate_check", note=f"Gate failures: {state['last_error']}")
        except LifecycleError:
            pass  # Candidate may not exist yet

        state = set_current_node(state, "complete")  # Halt graph
        return update_state_timestamp(state)