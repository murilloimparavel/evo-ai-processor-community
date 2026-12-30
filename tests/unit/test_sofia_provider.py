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
