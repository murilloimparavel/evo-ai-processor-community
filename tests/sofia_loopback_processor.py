"""Isolated A2A test adapter for the CRM loopback spec. No external model."""
import asyncio
import json
import os
import runpy
import sys
from pathlib import Path
from urllib.parse import urlsplit

assert urlsplit(os.environ["EVO_AI_CRM_URL"]).hostname == "127.0.0.1"
runpy.run_path("tests/conftest.py")
from google.adk.runners import InMemoryRunner
from google.genai import types
from src.api.a2a_routes import build_a2a_artifacts
from src.services.adk.agents.llm_agent_builder import _assemble_llm_agent
from src.services.adk.runners.standard_runner import _event_has_queue_result, _queue_reply
from src.services.adk.tools.evo_crm.transfer_to_human import create_transfer_to_human_tool


from google.adk.models.base_llm import BaseLlm


class OfflineModel(BaseLlm):
    async def generate_content_async(self, *args, **kwargs):
        raise AssertionError("Explicit handoff must not require inference")
        yield


async def main():
    cid, uid, message, dest = sys.argv[1:]
    assert message == "Quero falar com um atendente humano agora."
    tool = create_transfer_to_human_tool(queue_only=True, bound_conversation=cid, bound_contact=uid)
    agent = _assemble_llm_agent(dict(name="sofia_orquestradora_crcn", tools=[tool], model=OfflineModel(model="test")), [])
    runner = InMemoryRunner(agent=agent, app_name="test")
    session = await runner.session_service.create_session(app_name="test", user_id=uid)
    failed = False
    try:
        async for event in runner.run_async(user_id=uid, session_id=session.id,
                                           new_message=types.Content(role="user", parts=[types.Part(text=message)])):
            failed |= _event_has_queue_result(event.model_dump(), failed=True, recoverable=True)
        assert failed
        artifacts = build_a2a_artifacts(_queue_reply("", False, failed), recover_queue=failed)
        Path(dest).write_text(json.dumps(artifacts))
    finally:
        await runner.close()


asyncio.run(main())
