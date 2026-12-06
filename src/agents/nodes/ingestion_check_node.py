"""Ingestion check node: resolves source_file via IngestionRegistry."""

from src.agents.state import AgentState, set_current_node, update_state_timestamp
from src.ingestion import IngestionRegistry, IngestionError
from src.db import SqliteCandidateRepository, LifecycleError


def ingestion_check_node(state: AgentState) -> AgentState:
    """
    Resolve source_file via IngestionRegistry before any media processing.
    If unresolved -> checkpoint, pause at status=awaiting_source.
    If resolved -> apply receipt, proceed.
    """
    job = state["job"]
    candidate_id = state["candidate_id"]
    repo = SqliteCandidateRepository()

    registry = IngestionRegistry()
    receipt = registry.ingest(job, probe_duration=True)

    if receipt is None:
        # Source file not available locally
        state = dict(state)
        state["source_resolved"] = False
        state["last_error"] = f"Source file not available locally: {job.get('source_file')!r}"

        # Update SQLite status to awaiting_source
        try:
            repo.transition_status(candidate_id, "awaiting_source", actor="ingestion_check", note=state["last_error"])
        except LifecycleError:
            pass

        state = set_current_node(state, "complete")  # Pause graph
        return update_state_timestamp(state)

    # Source resolved - apply receipt to job
    enriched_job = receipt.apply_to_job(job)

    state = dict(state)
    state["source_resolved"] = True
    state["job"] = enriched_job

    # Store ingestion metadata
    enriched_job["ingestion_receipt"] = {
        "source_file_relative": receipt.source_file_relative,
        "source_acquisition_method": receipt.source_acquisition_method,
        "source_sha256": receipt.source_sha256,
        "original_duration_seconds": receipt.original_duration_seconds,
    }

    # Update candidate with source info
    try:
        repo.transition_status(candidate_id, "triaged", actor="ingestion_check", note=f"Source resolved via {receipt.source_acquisition_method}")
    except LifecycleError:
        pass

    state = set_current_node(state, "hook_script_node")
    return update_state_timestamp(state)