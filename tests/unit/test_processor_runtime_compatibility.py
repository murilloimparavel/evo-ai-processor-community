"""Exercise the ADK and LangGraph interfaces used by Processor without a provider."""

from types import SimpleNamespace

import pytest
from google.adk.agents import LlmAgent
from google.adk.events import Event
from google.adk.models.lite_llm import LiteLlm
from sqlalchemy.orm import Session

from src.services.adk.agents.workflow_agent import WorkflowAgent
from src.utils.llm_model_routing import normalize_model_for_provider


def test_adk_accepts_litellm_openrouter_configuration():
    name, kwargs = normalize_model_for_provider("openai/gpt-4.1", "openrouter")
    model = LiteLlm(model=name, api_key="test-only", **kwargs)
    agent = LlmAgent(name="processor", model=model)

    assert agent.model.model == "openrouter/openai/gpt-4.1"


@pytest.mark.asyncio
async def test_workflow_runs_start_node_and_terminates_without_edges():
    flow = {"nodes": [{"id": "start", "type": "start-node", "data": {}}], "edges": []}
    context = SimpleNamespace(session=SimpleNamespace(events=[]))
    with Session() as db:
        agent = WorkflowAgent(name="workflow", flow_json=flow, db=db)
        graph = await agent._create_graph(context, flow)
        result = await graph.ainvoke(
            {"content": [Event(author="user")], "session_id": "session"}
        )

    assert result["status"] == "started"
    assert result["session_id"] == "session"
    assert "start" in result["node_outputs"]
