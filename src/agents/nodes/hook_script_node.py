"""Hook script node: generates bilingual opening hook banners via hook_agent."""

from src.agents.state import AgentState, set_current_node, update_state_timestamp
from src.hook_agent import run_hook_agent, TemplateHookGenerator


def hook_script_node(state: AgentState) -> AgentState:
    """
    Generate 1-3s EN & AR opening hook banners and narration script for all 5 categories.
    Uses TemplateHookGenerator with series_templates.yaml.
    """
    job = state["job"]

    # Run hook agent to populate hook_text_en and hook_text_ar
    enriched_job, hook_pair = run_hook_agent(job, generator=TemplateHookGenerator())

    state = dict(state)
    state["job"] = enriched_job
    state["hook_result"] = {
        "hook_text_en": hook_pair.hook_text_en,
        "hook_text_ar": hook_pair.hook_text_ar,
        "start_seconds": hook_pair.start_seconds,
        "end_seconds": hook_pair.end_seconds,
    }

    state = set_current_node(state, "editor_node")
    return update_state_timestamp(state)