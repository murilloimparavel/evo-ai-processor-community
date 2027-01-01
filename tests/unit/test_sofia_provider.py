from unittest.mock import AsyncMock

import pytest
from google.adk.models.lite_llm import LiteLlm, LiteLLMClient
from litellm.exceptions import APIError

from src.services.adk.sofia_provider import SofiaProvider


def error(message="the provider failed during generation", code=500):
    return APIError(message=message, status_code=code, model="openrouter/test", llm_provider="openrouter")


@pytest.mark.asyncio
async def test_retry_only_generation_after_search(monkeypatch):
    client = LiteLlm(model="openrouter/test", llm_client=SofiaProvider()).llm_client
    call = AsyncMock(side_effect=[error(), "ok"])
    monkeypatch.setattr(LiteLLMClient, "acompletion", call)
    history = [{"role": "tool", "tool_call_id": "call_123", "content": "OB02J"}]
    assert await client.acompletion("openrouter/test", history, [], stream=False) == "ok"
    assert call.await_count == 2
    assert call.await_args_list[0] == call.await_args_list[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("model,stream,exc,count", [
    ("openrouter/test", False, error(), 2),
    ("openrouter/test", True, error(), 1),
    ("openrouter/test", False, error(code=401), 1),
    ("openrouter/test", False, error(code=429), 1),
    ("openrouter/test", False, error("invalid input"), 1),
    ("other/test", False, error(), 1),
])
async def test_stop_on_persistent_or_unrelated_failure(monkeypatch, model, stream, exc, count):
    call = AsyncMock(side_effect=exc)
    monkeypatch.setattr(LiteLLMClient, "acompletion", call)
    with pytest.raises(APIError):
        await SofiaProvider().acompletion(model, [], [], stream=stream)
    assert call.await_count == count


@pytest.mark.asyncio
@pytest.mark.parametrize("last", ["ok", error()])
async def test_persistent_failure_after_tool_has_one_bounded_recovery(monkeypatch, last):
    wait = AsyncMock()
    monkeypatch.setattr("src.services.adk.sofia_provider.asyncio.sleep", wait)
    call = AsyncMock(side_effect=[error(), error(), last])
    monkeypatch.setattr(LiteLLMClient, "acompletion", call)
    history = [{"role": "tool", "tool_call_id": "call_456", "content": "catalog result"}]
    request = SofiaProvider().acompletion("openrouter/test", history, [], stream=False)
    if isinstance(last, Exception):
        with pytest.raises(APIError):
            await request
    else:
        assert await request == "ok"
    assert [item.args[0] for item in wait.await_args_list] == [0.5, 3.0]
    assert call.await_count == 3
    assert all(item == call.await_args_list[0] for item in call.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ['{"name":', '[]', '{"x":1,"x":2}', '{"x":NaN}', '{"x":"invalid"}', '{"x":1,"extra":2}'])
async def test_invalid_parallel_call_is_replaced_before_execution(monkeypatch, bad):
    from litellm import ModelResponse

    def reply(args):
        return ModelResponse(choices=[dict(index=0, finish_reason="tool_calls", message={
            "role": "assistant", "tool_calls": [
                {"type": "function", "id": str(i), "function": {"name": "lookup", "arguments": a}}
                for i, a in enumerate(args)]})])

    valid = reply(['{"x":2}'])
    call = AsyncMock(side_effect=[reply(['{"x":1}', bad]), valid])
    monkeypatch.setattr(LiteLLMClient, "acompletion", call)
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {
        "type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"]}}}]
    result = await SofiaProvider().acompletion("openrouter/test", [], tools, stream=False)
    assert result is valid and call.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True])
async def test_5678_adk_retries_only_unexecuted_generation(monkeypatch, persistent):
    from google.adk.runners import InMemoryRunner
    from google.genai.types import Content, Part
    from litellm import ModelResponse
    from src.services.adk.agents.llm_agent_builder import _assemble_llm_agent

    executed = []

    def buscar_opcoes(q: str) -> dict:
        """Consulta de teste."""
        executed.append(q)
        return {"result": "ok"}

    def response(args=None):
        msg = {"role": "assistant", "content": "Consulta concluída."}
        if args is not None:
            msg["tool_calls"] = [{"type": "function", "id": "query",
                                  "function": {"name": "buscar_opcoes", "arguments": args}}]
        return ModelResponse(model="openrouter/test", choices=[dict(
            index=0, finish_reason="tool_calls" if args is not None else "stop", message=msg)])

    malformed = response('{"q": "quarto')
    steps = [malformed, malformed] if persistent else [malformed, response('{"q":"apto"}'), response()]
    call = AsyncMock(side_effect=steps)
    monkeypatch.setattr(LiteLLMClient, "acompletion", call)
    agent = _assemble_llm_agent(dict(name="subagent_reservas_crcn", tools=[buscar_opcoes],
                                     model=LiteLlm(model="openrouter/test", llm_client=SofiaProvider())), [])
    runner = InMemoryRunner(agent=agent, app_name="test")
    session = await runner.session_service.create_session(app_name="test", user_id="synthetic")
    events = [event async for event in runner.run_async(
        user_id="synthetic", session_id=session.id,
        new_message=Content(role="user", parts=[Part(text="Quais as opções de hospedagem?")]))]
    replies = [event.content.parts[0].text for event in events if event.is_final_response()]
    assert len(replies) == 1
    assert executed == ([] if persistent else ["apto"])
    assert ("Quer que eu faça isso?" in replies[0]) == persistent
    assert call.await_count == (2 if persistent else 3)


@pytest.mark.asyncio
async def test_inline_invalid_args_never_execute_after_prior_tool(monkeypatch):
    from litellm import ModelResponse

    bad = ModelResponse(choices=[dict(index=0, finish_reason="stop", message={
        "role": "assistant", "content": '{"name":"lookup","arguments":"invalid-json"}'})])
    good = ModelResponse(choices=[dict(index=0, finish_reason="stop", message={
        "role": "assistant", "content": "Dados conferidos."})])
    call = AsyncMock(side_effect=[bad, good])
    monkeypatch.setattr(LiteLLMClient, "acompletion", call)
    history = [{"role": "tool", "tool_call_id": "previous", "content": "synthetic"}]
    result = await SofiaProvider().acompletion("openrouter/test", history, [], stream=False)
    assert result is good and call.await_count == 2
    assert call.await_args_list[0] == call.await_args_list[1]
