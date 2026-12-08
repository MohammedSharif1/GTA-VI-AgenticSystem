"""Unit and integration tests for the multi-agent orchestration package."""

import pytest
from unittest.mock import Mock, patch, MagicMock
from pathlib import Path

from src.agents.state import AgentState, create_initial_state, update_state_timestamp, set_current_node, increment_retry
from src.agents.graph import GraphRunner, run_agent_graph
from src.agents.utils import (
    route_after_scout,
    route_after_gates,
    route_after_ingestion,
    route_after_qa,
    classify_qa_failures,
)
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


class TestAgentState:
    """Tests for AgentState helpers."""

    def test_create_initial_state(self):
        job = {"id": "test_01", "source_type": "creator_clip"}
        state = create_initial_state("test_01", job)

        assert state["candidate_id"] == "test_01"
        assert state["job"] == job
        assert state["current_node"] == "scout_agent_node"
        assert state["retry_count"] == 0
        assert state["max_retries"] == 2
        assert state["gates_passed"] is False
        assert state["source_resolved"] is False

    def test_update_state_timestamp(self):
        state = create_initial_state("test", {})
        old_ts = state["updated_at"]
        import time
        time.sleep(0.01)  # Ensure timestamp changes
        new_state = update_state_timestamp(state)
        assert new_state["updated_at"] != old_ts

    def test_set_current_node(self):
        state = create_initial_state("test", {})
        new_state = set_current_node(state, "editor_node")
        assert new_state["current_node"] == "editor_node"

    def test_increment_retry(self):
        state = create_initial_state("test", {})
        assert state["retry_count"] == 0
        new_state = increment_retry(state)
        assert new_state["retry_count"] == 1
        new_state2 = increment_retry(new_state)
        assert new_state2["retry_count"] == 2


class TestRouting:
    """Tests for graph routing logic."""

    def test_route_after_scout(self):
        state = create_initial_state("test", {})
        assert route_after_scout(state) == "continue"

    def test_route_after_gates_passed(self):
        state = create_initial_state("test", {})
        state["gates_passed"] = True
        assert route_after_gates(state) == "continue"

    def test_route_after_gates_failed(self):
        state = create_initial_state("test", {})
        state["gates_passed"] = False
        assert route_after_gates(state) == "blocked"

    def test_route_after_ingestion_resolved(self):
        state = create_initial_state("test", {})
        state["source_resolved"] = True
        assert route_after_ingestion(state) == "continue"

    def test_route_after_ingestion_missing(self):
        state = create_initial_state("test", {})
        state["source_resolved"] = False
        assert route_after_ingestion(state) == "awaiting_source"

    def test_route_after_qa_passed(self):
        state = create_initial_state("test", {})
        state["qa_result"] = {"passed": True}
        assert route_after_qa(state) == "complete"

    def test_route_after_qa_max_retries(self):
        state = create_initial_state("test", {})
        state["retry_count"] = 2
        state["max_retries"] = 2
        state["qa_result"] = {"passed": False, "failures": [{"check": "duration", "detail": "too long"}]}
        assert route_after_qa(state) == "complete"

    def test_route_after_qa_retry_editor(self):
        state = create_initial_state("test", {})
        state["retry_count"] = 0
        state["qa_result"] = {"passed": False, "failures": [{"check": "safe_zone", "detail": "bottom margin violated"}]}
        assert route_after_qa(state) == "retry_editor"

    def test_route_after_qa_retry_localization(self):
        state = create_initial_state("test", {})
        state["retry_count"] = 0
        state["qa_result"] = {"passed": False, "failures": [{"check": "subtitle", "detail": "arabic sync issue"}]}
        assert route_after_qa(state) == "retry_localization"


class TestClassifyQAFailures:
    """Tests for QA failure classification."""

    def test_classify_editor_issues(self):
        mock_failure = Mock()
        mock_failure.name = "safe_zone"
        mock_failure.detail = "bottom margin violated"
        mock_qa = Mock()
        mock_qa.failures = [mock_failure]

        result = classify_qa_failures(mock_qa)
        assert len(result["editor"]) == 1
        assert len(result["localization"]) == 0

    def test_classify_localization_issues(self):
        mock_failure = Mock()
        mock_failure.name = "subtitle_sync"
        mock_failure.detail = "arabic subtitle timing off"
        mock_qa = Mock()
        mock_qa.failures = [mock_failure]

        result = classify_qa_failures(mock_qa)
        assert len(result["editor"]) == 0
        assert len(result["localization"]) == 1


class TestScoutAgentNode:
    """Tests for scout_agent_node."""

    def test_loads_existing_candidate(self, sandbox):
        from src.db import SqliteCandidateRepository
        repo = SqliteCandidateRepository()

        # Create a candidate in DB
        candidate = {
            "candidate_id": "existing_01",
            "id": "existing_01",
            "source_type": "creator_clip",
            "source_url": "https://example.com/clip",
            "creator_name": "TestCreator",
            "topic_summary": "Test Topic",
            "category": "new_discovery",
            "sensitivity": "Green",
            "start_time": 10.0,
            "end_time": 35.0,
            "status": "triaged",
        }
        repo.save_candidate(candidate)

        state = create_initial_state("existing_01", {})
        result = scout_agent_node(state)

        assert result["scout_result"]["source"] == "existing"
        assert result["scout_result"]["loaded_from_db"] is True
        assert result["job"]["candidate_id"] == "existing_01"
        assert result["current_node"] == "gate_check_node"


class TestGateCheckNode:
    """Tests for gate_check_node."""

    def test_passes_valid_job(self, sandbox):
        from src.db import SqliteCandidateRepository
        repo = SqliteCandidateRepository()

        candidate = {
            "candidate_id": "gate_test_01",
            "id": "gate_test_01",
            "source_type": "creator_clip",
            "source_url": "https://example.com/clip",
            "creator_name": "ValidCreator",
            "topic_summary": "Valid Topic",
            "category": "new_discovery",
            "sensitivity": "Green",
            "start_time": 10.0,
            "end_time": 35.0,
            "status": "triaged",
            "commercial_use": False,
        }
        repo.save_candidate(candidate)

        state = create_initial_state("gate_test_01", candidate)
        state["job"] = candidate

        result = gate_check_node(state)

        assert result["gates_passed"] is True
        assert result["current_node"] == "ingestion_check_node"

    def test_blocks_invalid_job(self, sandbox):
        from src.db import SqliteCandidateRepository
        repo = SqliteCandidateRepository()

        candidate = {
            "candidate_id": "gate_test_02",
            "id": "gate_test_02",
            "source_type": "creator_clip",
            "source_url": "https://example.com/clip",
            "creator_name": "ValidCreator",
            "topic_summary": "Valid Topic",
            "category": "new_discovery",
            "sensitivity": "Red",  # Blocked sensitivity
            "start_time": 10.0,
            "end_time": 35.0,
            "status": "triaged",
            "commercial_use": False,
        }
        repo.save_candidate(candidate)

        state = create_initial_state("gate_test_02", candidate)
        state["job"] = candidate

        result = gate_check_node(state)

        assert result["gates_passed"] is False
        assert result["current_node"] == "complete"
        assert "Red" in result["last_error"]


class TestIngestionCheckNode:
    """Tests for ingestion_check_node."""

    def test_resolves_existing_source(self, sandbox, tmp_path):
        from src.db import SqliteCandidateRepository
        from src.paths import raw_media_dir
        repo = SqliteCandidateRepository()

        # Create a dummy source file
        raw_dir = raw_media_dir()
        raw_dir.mkdir(parents=True, exist_ok=True)
        demo_file = raw_dir / "test_source.mp4"
        demo_file.write_bytes(b"fake video content")

        candidate = {
            "candidate_id": "ingest_test_01",
            "id": "ingest_test_01",
            "source_type": "operator_original",
            "source_url": "https://example.com/clip",
            "creator_name": "TestCreator",
            "topic_summary": "Test Topic",
            "category": "new_discovery",
            "sensitivity": "Green",
            "start_time": 10.0,
            "end_time": 35.0,
            "status": "triaged",
            "source_file": "test_source.mp4",
            "commercial_use": False,
        }
        repo.save_candidate(candidate)

        state = create_initial_state("ingest_test_01", candidate)
        state["job"] = candidate

        result = ingestion_check_node(state)

        assert result["source_resolved"] is True
        assert "ingestion_receipt" in result["job"]
        assert result["current_node"] == "hook_script_node"

    def test_pauses_on_missing_source(self, sandbox):
        from src.db import SqliteCandidateRepository
        repo = SqliteCandidateRepository()

        candidate = {
            "candidate_id": "ingest_test_02",
            "id": "ingest_test_02",
            "source_type": "creator_clip",
            "source_url": "https://example.com/clip",
            "creator_name": "TestCreator",
            "topic_summary": "Test Topic",
            "category": "new_discovery",
            "sensitivity": "Green",
            "start_time": 10.0,
            "end_time": 35.0,
            "status": "triaged",
            "source_file": "nonexistent.mp4",
            "commercial_use": False,
        }
        repo.save_candidate(candidate)

        state = create_initial_state("ingest_test_02", candidate)
        state["job"] = candidate

        result = ingestion_check_node(state)

        assert result["source_resolved"] is False
        assert result["current_node"] == "complete"
        assert "not available" in result["last_error"]


class TestHookScriptNode:
    """Tests for hook_script_node."""

    def test_generates_hooks(self, sandbox):
        job = {
            "id": "hook_test_01",
            "candidate_id": "hook_test_01",
            "source_type": "operator_original",
            "topic_summary": "Hidden Cave Discovery",
            "category": "new_discovery",
        }

        state = create_initial_state("hook_test_01", job)
        state["job"] = job

        result = hook_script_node(state)

        assert "hook_result" in result
        assert result["hook_result"]["hook_text_en"]
        assert result["hook_result"]["hook_text_ar"]
        assert result["hook_result"]["start_seconds"] == 0.0
        assert result["hook_result"]["end_seconds"] == 3.0
        assert result["current_node"] == "editor_node"


class TestGraphRunner:
    """Tests for GraphRunner execution."""

    def test_linear_execution(self):
        """Test that GraphRunner executes nodes in sequence."""
        call_order = []

        def node_a(state):
            call_order.append("a")
            return set_current_node(state, "b")

        def node_b(state):
            call_order.append("b")
            return set_current_node(state, "c")

        def node_c(state):
            call_order.append("c")
            return set_current_node(state, "complete")

        runner = GraphRunner()
        runner.add_node("a", node_a)
        runner.add_node("b", node_b)
        runner.add_node("c", node_c)

        state = create_initial_state("test", {})
        state["current_node"] = "a"

        final = runner.run(state)

        assert call_order == ["a", "b", "c"]
        assert final["current_node"] == "complete"

    def test_early_exit_blocked(self):
        """Test early exit on blocked route."""
        def node_a(state):
            return set_current_node(state, "b")

        def node_b(state):
            return dict(state, gates_passed=False, current_node="complete")

        runner = GraphRunner()
        runner.add_node("a", node_a)
        runner.add_node("b", node_b)
        runner.add_route("b", route_after_gates)

        state = create_initial_state("test", {})
        state["current_node"] = "a"

        final = runner.run(state)

        assert final["current_node"] == "complete"
        assert final["gates_passed"] is False


class TestIntegration:
    """Integration tests for the full agent graph (requires demo file)."""

    @pytest.mark.integration
    def test_demo_mode_requires_source_file(self, sandbox):
        """Test that --demo mode auto-generates demo.mp4 and runs the full pipeline."""
        from src.run import _run_agent_command
        import argparse

        args = argparse.Namespace(demo=True, candidate=None, discover=False, resume=None)
        result = _run_agent_command(args)
        # Should return 0 (success) because demo.mp4 is auto-generated
        assert result == 0


# Pytest configuration for integration marker
def pytest_configure(config):
    config.addinivalue_line("markers", "integration: marks tests as integration tests requiring demo media")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])