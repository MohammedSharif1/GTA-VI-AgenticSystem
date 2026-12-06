"""Typed state definitions for the multi-agent graph."""

from typing import TypedDict, Optional, Literal
from datetime import datetime, timezone


class AgentState(TypedDict):
    """Complete state carried through the agent graph."""

    # Input
    candidate_id: str
    job: dict

    # Runtime state
    current_node: str
    retry_count: int
    max_retries: int
    last_error: Optional[str]

    # Gate / ingestion status
    gates_passed: bool
    source_resolved: bool

    # Artifacts produced at each stage
    scout_result: Optional[dict]
    hook_result: Optional[dict]
    editor_result: Optional[dict]
    audio_result: Optional[dict]
    localization_result: Optional[dict]
    qa_result: Optional[dict]

    # Final outputs
    output_en_path: Optional[str]
    output_ar_path: Optional[str]
    audio_strategy: Optional[str]

    # Checkpoint metadata
    updated_at: str
    checkpoint_id: Optional[str]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def create_initial_state(candidate_id: str, job: dict) -> AgentState:
    """Create a fresh AgentState for a new graph run."""
    return AgentState(
        candidate_id=candidate_id,
        job=job,
        current_node="scout_agent_node",
        retry_count=0,
        max_retries=2,
        last_error=None,
        gates_passed=False,
        source_resolved=False,
        scout_result=None,
        hook_result=None,
        editor_result=None,
        audio_result=None,
        localization_result=None,
        qa_result=None,
        output_en_path=None,
        output_ar_path=None,
        audio_strategy=None,
        updated_at=_now_iso(),
        checkpoint_id=None,
    )


def update_state_timestamp(state: AgentState) -> AgentState:
    """Return a new state with updated timestamp."""
    new_state = dict(state)
    new_state["updated_at"] = _now_iso()
    return new_state


def set_current_node(state: AgentState, node_name: str) -> AgentState:
    """Return a new state with updated current_node."""
    new_state = dict(state)
    new_state["current_node"] = node_name
    new_state["updated_at"] = _now_iso()
    return new_state


def increment_retry(state: AgentState) -> AgentState:
    """Return a new state with incremented retry_count."""
    new_state = dict(state)
    new_state["retry_count"] = state["retry_count"] + 1
    new_state["updated_at"] = _now_iso()
    return new_state