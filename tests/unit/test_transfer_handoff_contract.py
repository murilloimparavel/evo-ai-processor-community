import pytest

from src.services.adk.tools.evo_crm import transfer_to_human as transfer_module
from src.services.adk.tools.evo_crm.transfer_to_human import (
    _resolve_transfer_target,
    _transfer_confirmed,
)
from src.services.adk.runners.standard_runner import (
    _event_has_successful_terminal_handoff,
)


def test_new_team_target_resolves_only_as_team():
    assert _resolve_transfer_target(
        {"target_type": "team", "target_id": "team-1"}
    ) == (None, "team-1")


def test_new_agent_target_resolves_only_as_assignee():
    assert _resolve_transfer_target(
        {"target_type": "agent", "target_id": "agent-1"}
    ) == ("agent-1", None)


def test_legacy_target_is_temporarily_supported_without_guessing():
    assert _resolve_transfer_target(
        {"transferTo": "team", "teamId": "team-legacy"}
    ) == (None, "team-legacy")
    assert _resolve_transfer_target(
        {"target_type": "team", "teamId": "wrong-shape"}
    ) == (None, None)


def test_transfer_confirmation_requires_open_status_and_matching_destination():
    assert _transfer_confirmed(
        {"data": {"status": "open", "assignee_id": "agent-1"}}, "agent-1", None
    )
    assert _transfer_confirmed(
        {"conversation": {"status": "open", "team_id": "team-1"}}, None, "team-1"
    )
    assert not _transfer_confirmed(
        {"data": {"status": "pending", "assignee_id": "agent-1"}}, "agent-1", None
    )
    assert not _transfer_confirmed(
        {"data": {"status": "open", "assignee_id": "agent-2"}}, "agent-1", None
    )
    assert not _transfer_confirmed({"success": True}, "agent-1", None)


@pytest.mark.asyncio
async def test_transfer_posts_atomic_handoff_and_does_not_report_uncertain_success(monkeypatch):
    class StubClient:
        def __init__(self):
            self.calls = []

        async def post(self, endpoint, json_data):
            self.calls.append((endpoint, json_data))
            if endpoint.endswith("/assignments"):
                return {"name": "Human"}
            return {"data": {"status": "open", "assignee_id": "agent-1"}}

    stub = StubClient()
    monkeypatch.setattr(transfer_module, "EvoCrmClient", lambda: stub)
    tool = transfer_module.create_transfer_to_human_tool()
    result = await tool.func(conversation_id="conversation-1", assignee_id="agent-1")

    assert result["status"] == "success"
    assert stub.calls == [
        ("/conversations/conversation-1/assignments", {"assignee_id": "agent-1", "bot_handoff": True}),
        (
            "/conversations/conversation-1/toggle_status",
            {"status": "open", "bot_handoff": True, "assignee_id": "agent-1"},
        ),
    ]

    async def uncertain_response(endpoint, json_data):
        if endpoint.endswith("/assignments"):
            return {"name": "Human"}
        return {"data": {"status": "open", "assignee_id": "agent-2"}}

    stub.post = uncertain_response
    result = await tool.func(conversation_id="conversation-1", assignee_id="agent-1")
    assert result["status"] == "error"


def test_handoff_marker_requires_successful_transfer_tool_result():
    event = {
        "content": {
            "parts": [
                {
                    "function_response": {
                        "name": "transfer_to_human",
                        "response": {
                            "status": "success",
                            "terminal_handoff": True,
                        },
                    }
                }
            ]
        }
    }
    assert _event_has_successful_terminal_handoff(event)


def test_handoff_marker_ignores_failed_or_unrelated_tool_results():
    failed = {
        "content": {
            "parts": [
                {
                    "function_response": {
                        "name": "transfer_to_human",
                        "response": {"status": "error", "terminal_handoff": True},
                    }
                }
            ]
        }
    }
    unrelated = {
        "content": {
            "parts": [
                {
                    "function_response": {
                        "name": "manage_conversation_labels",
                        "response": {
                            "status": "success",
                            "terminal_handoff": True,
                        },
                    }
                }
            ]
        }
    }
    assert not _event_has_successful_terminal_handoff(failed)
    assert not _event_has_successful_terminal_handoff(unrelated)


@pytest.mark.asyncio
async def test_status_failure_never_promises_human_transfer(monkeypatch):
    calls = []

    class Client:
        async def post(self, endpoint, json_data):
            calls.append(endpoint)
            if endpoint.endswith("/toggle_status"):
                raise RuntimeError("409 destination changed")
            return {"success": True}

    monkeypatch.setattr(transfer_module, "EvoCrmClient", Client)
    tool = transfer_module.create_transfer_to_human_tool()
    result = await tool.func(conversation_id="test", team_id="support")
    assert result["status"] == "error"
    assert not result.get("terminal_handoff")
    assert len(calls) == 2
