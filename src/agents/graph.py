"""Lightweight typed state-graph runner with SQLite checkpointing."""

from typing import Callable, Literal

from src.agents.state import AgentState, update_state_timestamp
from src.db import SqliteCandidateRepository, LifecycleError


NodeFunc = Callable[[AgentState], AgentState]
RouteFunc = Callable[[AgentState], Literal["continue", "blocked", "awaiting_source", "complete", "retry_editor", "retry_localization"]]


class GraphRunner:
    """Executes a linear graph with conditional branches and SQLite checkpoints."""

    def __init__(self, repo: SqliteCandidateRepository | None = None):
        self.repo = repo or SqliteCandidateRepository()
        self.nodes: dict[str, NodeFunc] = {}
        self.routes: dict[str, RouteFunc] = {}

    def add_node(self, name: str, func: NodeFunc) -> None:
        self.nodes[name] = func

    def add_route(self, from_node: str, func: RouteFunc) -> None:
        self.routes[from_node] = func

    def run(self, initial_state: AgentState) -> AgentState:
        """Execute the graph from initial state to completion."""
        state = dict(initial_state)
        candidate_id = state["candidate_id"]

        while True:
            node_name = state["current_node"]

            if node_name == "complete":
                break

            if node_name not in self.nodes:
                raise ValueError(f"Unknown node: {node_name}")

            # Execute current node
            node_func = self.nodes[node_name]
            try:
                state = node_func(state)
            except Exception as exc:
                state["last_error"] = str(exc)
                state["current_node"] = "complete"
                state = update_state_timestamp(state)
                self._checkpoint(candidate_id, state)
                raise

            # Checkpoint after each node
            self._checkpoint(candidate_id, state)

            # Determine next node via route function
            route_func = self.routes.get(node_name)
            if route_func:
                decision = route_func(state)
                if decision == "blocked":
                    state["current_node"] = "complete"
                elif decision == "awaiting_source":
                    state["current_node"] = "complete"
                elif decision == "complete":
                    state["current_node"] = "complete"
                elif decision == "retry_editor":
                    state["current_node"] = "editor_node"
                elif decision == "retry_localization":
                    state["current_node"] = "localization_node"
                else:  # "continue"
                    # Node should have set current_node; if not, advance sequentially
                    if state["current_node"] == node_name:
                        state = self._next_sequential_node(state)
            else:
                # No route function - node should have set current_node
                if state["current_node"] == node_name:
                    state = self._next_sequential_node(state)

            if state["current_node"] == "complete":
                break

            state = update_state_timestamp(state)

        return state

    def _next_sequential_node(self, state: AgentState) -> AgentState:
        """Move to the next node in the predefined sequence."""
        sequence = [
            "scout_agent_node",
            "gate_check_node",
            "ingestion_check_node",
            "hook_script_node",
            "editor_node",
            "audio_engineer_node",
            "localization_node",
            "qa_gate_node",
        ]
        current = state["current_node"]
        try:
            idx = sequence.index(current)
            if idx + 1 < len(sequence):
                state["current_node"] = sequence[idx + 1]
        except ValueError:
            pass
        return update_state_timestamp(state)

    def _checkpoint(self, candidate_id: str, state: AgentState) -> None:
        """Persist graph state to SQLite."""
        try:
            import json
            checkpoint_data = {
                "current_node": state["current_node"],
                "retry_count": state["retry_count"],
                "gates_passed": state["gates_passed"],
                "source_resolved": state["source_resolved"],
                "scout_result": state["scout_result"],
                "hook_result": state["hook_result"],
                "editor_result": state["editor_result"],
                "audio_result": state["audio_result"],
                "localization_result": state["localization_result"],
                "qa_result": state["qa_result"],
                "output_en_path": state["output_en_path"],
                "output_ar_path": state["output_ar_path"],
                "audio_strategy": state["audio_strategy"],
                "last_error": state["last_error"],
                "updated_at": state["updated_at"],
            }
            # Store checkpoint in candidate flags_json or a dedicated table
            # For now, update candidate with serialized checkpoint
            candidate = self.repo.get_candidate(candidate_id)
            if candidate:
                flags = candidate.get("flags", [])
                # Add checkpoint as a flag entry
                checkpoint_flag = {
                    "type": "agent_checkpoint",
                    "node": state["current_node"],
                    "data": checkpoint_data,
                    "timestamp": state["updated_at"],
                }
                flags.append(checkpoint_flag)
                # Keep only last 10 checkpoints
                if len(flags) > 10:
                    flags = flags[-10:]
                self.repo.save_candidate({
                    "candidate_id": candidate_id,
                    "status": candidate["status"],
                    "input": candidate,
                    "flags": flags,
                })
        except Exception:
            # Checkpoint failure should not block the graph
            pass


def run_agent_graph(initial_state: AgentState, repo: SqliteCandidateRepository | None = None) -> AgentState:
    """Convenience function to run the full agent graph with default nodes."""
    from src.agents.nodes import (
        scout_agent_node,
        gate_check_node,
        ingestion_check_node,
        hook_script_node,
        editor_node,
        audio_engineer_node,
        localization_node,
        qa_gate_node,
    )
    from src.agents.utils import (
        route_after_scout,
        route_after_gates,
        route_after_ingestion,
        route_after_qa,
    )

    runner = GraphRunner(repo)
    runner.add_node("scout_agent_node", scout_agent_node)
    runner.add_node("gate_check_node", gate_check_node)
    runner.add_node("ingestion_check_node", ingestion_check_node)
    runner.add_node("hook_script_node", hook_script_node)
    runner.add_node("editor_node", editor_node)
    runner.add_node("audio_engineer_node", audio_engineer_node)
    runner.add_node("localization_node", localization_node)
    runner.add_node("qa_gate_node", qa_gate_node)

    runner.add_route("scout_agent_node", route_after_scout)
    runner.add_route("gate_check_node", route_after_gates)
    runner.add_route("ingestion_check_node", route_after_ingestion)
    runner.add_route("qa_gate_node", route_after_qa)

    return runner.run(initial_state)