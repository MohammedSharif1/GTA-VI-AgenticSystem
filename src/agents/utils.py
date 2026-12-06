"""Shared utilities and routing logic for the agent graph."""

from typing import Literal
from src.agents.state import AgentState


def route_after_scout(state: AgentState) -> Literal["continue", "blocked"]:
    """After scout: always proceed to gate check."""
    return "continue"


def route_after_gates(state: AgentState) -> Literal["continue", "blocked"]:
    """After gate check: continue if gates passed, else blocked."""
    if state["gates_passed"]:
        return "continue"
    return "blocked"


def route_after_ingestion(state: AgentState) -> Literal["continue", "awaiting_source"]:
    """After ingestion check: continue if source resolved, else pause."""
    if state["source_resolved"]:
        return "continue"
    return "awaiting_source"


def route_after_qa(state: AgentState) -> Literal["complete", "retry_editor", "retry_localization"]:
    """After QA: complete if passed, retry editor or localization if failed."""
    qa_result = state.get("qa_result")
    if not qa_result:
        return "complete"

    if qa_result.get("passed"):
        return "complete"

    retry_count = state["retry_count"]
    max_retries = state["max_retries"]

    if retry_count >= max_retries:
        return "complete"  # Will transition to qa_failed in qa_gate_node

    failures = qa_result.get("failures", [])
    # Route based on failure type
    for failure in failures:
        check_name = failure.get("check", "").lower()
        detail = failure.get("detail", "").lower()
        if "safe_zone" in check_name or "safe_zone" in detail:
            return "retry_editor"
        if "duration" in check_name or "duration" in detail:
            return "retry_editor"
        if "dimension" in check_name or "dimension" in detail:
            return "retry_editor"
        if "subtitle" in check_name or "subtitle" in detail:
            return "retry_localization"
        if "translation" in check_name or "translation" in detail:
            return "retry_localization"
        if "arabic" in check_name or "arabic" in detail:
            return "retry_localization"

    # Default: retry editor for geometry issues, localization for text issues
    return "retry_editor"


def classify_qa_failures(qa_report) -> dict:
    """Classify QA failures into editor vs localization issues."""
    editor_issues = []
    localization_issues = []

    for failure in qa_report.failures:
        check = failure.name.lower()
        detail = failure.detail.lower()
        if any(k in check or k in detail for k in ["safe_zone", "duration", "dimension", "aspect", "even_dimension"]):
            editor_issues.append(failure)
        elif any(k in check or k in detail for k in ["subtitle", "translation", "arabic", "audio_present", "audio_muted"]):
            localization_issues.append(failure)
        else:
            # Default to editor for unknown issues
            editor_issues.append(failure)

    return {
        "editor": editor_issues,
        "localization": localization_issues,
    }