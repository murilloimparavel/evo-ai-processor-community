import pytest

from src.services.adk.tools.evo_crm import transfer_to_human as transfer_module
from src.services.adk.tools.evo_crm.transfer_to_human import (
    _resolve_transfer_target,
    _transfer_confirmed,
)
from src.services.adk.runners.standard_runner import (
    _event_has_successful_terminal_handoff,
    _event_has_queue_result,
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


def test_queue_transfer_confirmation_requires_explicit_null_assignments():
    from src.services.adk.tools.evo_crm.transfer_to_human import _queue_transfer_confirmed

    assert _queue_transfer_confirmed({"data": {"status": "open", "assignee_id": None, "team_id": None}})
    assert not _queue_transfer_confirmed({"data": {"status": "open", "assignee_id": None}})
    assert not _queue_transfer_confirmed({"data": {"status": "open", "assignee_id": None, "team_id": "team-1"}})
    assert not _queue_transfer_confirmed({"data": {"status": "pending", "assignee_id": None, "team_id": None}})
    assert not _queue_transfer_confirmed({"status": "open", "assignee_id": None, "team_id": None})


@pytest.mark.asyncio
async def test_queue_only_handoff_posts_only_queue_toggle_and_uses_session_id(monkeypatch):
    from types import SimpleNamespace

    class QueueClient:
        def __init__(self):
            self.calls = []

        async def get(self, endpoint):
            self.calls.append(("GET", endpoint))
            return {"status": "pending", "assignee_id": None, "team_id": None}

        async def post(self, endpoint, json_data):
            self.calls.append(("POST", endpoint, json_data))
            return {"data": {"status": "open", "assignee_id": None, "team_id": None}}

    client = QueueClient()
    monkeypatch.setattr(transfer_module, "EvoCrmClient", lambda: client)
    tool = transfer_module.create_transfer_to_human_tool(queue_only=True)
    result = await tool.func(
        conversation_id="model-generated-id",
        assignee_id="model-agent-id",
        tool_context=SimpleNamespace(state={"evoai_crm_data": {"conversation_id": "session-conversation"}}),
    )

    assert result["status"] == "success"
    assert client.calls == [
        ("GET", "/conversations/session-conversation"),
        (
            "POST",
            "/conversations/session-conversation/toggle_status",
            {"status": "open", "bot_handoff": True, "queue_only": True},
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("destination", [{"assignee_id": "old-agent"}, {"team_id": "old-team"}])
async def test_queue_only_delegates_pending_assignment_to_crm_atomic_guard(monkeypatch, destination):
    from types import SimpleNamespace

    class QueueClient:
        def __init__(self):
            self.calls = []

        async def get(self, endpoint):
            self.calls.append(("GET", endpoint))
            return {"status": "pending", **destination}

        async def post(self, endpoint, json_data):
            self.calls.append(("POST", endpoint, json_data))
            # The CRM guard confirmed the stale assignment was cleared atomically.
            return {"data": {"status": "open", "assignee_id": None, "team_id": None}}

    client = QueueClient()
    monkeypatch.setattr(transfer_module, "EvoCrmClient", lambda: client)
    tool = transfer_module.create_transfer_to_human_tool(queue_only=True)
    result = await tool.func(
        tool_context=SimpleNamespace(state={"conversation_id": "session-conversation"}),
    )

    assert result["status"] == "success"
    assert result["queue_only"] is True
    assert client.calls == [
        ("GET", "/conversations/session-conversation"),
        (
            "POST",
            "/conversations/session-conversation/toggle_status",
            {"status": "open", "bot_handoff": True, "queue_only": True},
        ),
    ]


@pytest.mark.asyncio
async def test_queue_only_preserves_open_assigned_conversation(monkeypatch):
    from types import SimpleNamespace

    calls = []

    class QueueClient:
        async def get(self, endpoint):
            calls.append(("GET", endpoint))
            return {"status": "open", "assignee_id": "current-agent", "team_id": None}

        async def post(self, endpoint, json_data):
            pytest.fail("An open conversation with an assignee must remain untouched")

    monkeypatch.setattr(transfer_module, "EvoCrmClient", QueueClient)
    tool = transfer_module.create_transfer_to_human_tool(queue_only=True)
    result = await tool.func(
        tool_context=SimpleNamespace(state={"conversation_id": "session-conversation"}),
    )

    assert result["status"] == "error"
    assert result["assignee_id"] == "current-agent"
    assert calls == [("GET", "/conversations/session-conversation")]


@pytest.mark.asyncio
async def test_queue_only_handoff_rejects_unconfirmed_success(monkeypatch):
    from types import SimpleNamespace

    class QueueClient:
        async def get(self, endpoint):
            return {"status": "pending", "assignee_id": None, "team_id": None}

        async def post(self, endpoint, json_data):
            return {"data": {"status": "open", "assignee_id": None}}

    monkeypatch.setattr(transfer_module, "EvoCrmClient", QueueClient)
    tool = transfer_module.create_transfer_to_human_tool(queue_only=True)
    result = await tool.func(
        conversation_id="generated",
        tool_context=SimpleNamespace(state={"conversation_id": "session-conversation"}),
    )
    assert result["status"] == "error"


@pytest.mark.asyncio
async def test_transfer_posts_atomic_handoff_and_does_not_report_uncertain_success(monkeypatch):
    class StubClient:
        def __init__(self):
            self.calls = []

        async def get(self, endpoint):
            self.calls.append(("GET", endpoint))
            return {"status": "pending", "assignee_id": None, "team_id": None}

        async def post(self, endpoint, json_data):
            self.calls.append(("POST", endpoint, json_data))
            if endpoint.endswith("/assignments"):
                return {"name": "Human"}
            return {"data": {"status": "open", "assignee_id": "agent-1"}}

    stub = StubClient()
    monkeypatch.setattr(transfer_module, "EvoCrmClient", lambda: stub)
    tool = transfer_module.create_transfer_to_human_tool()
    result = await tool.func(conversation_id="conversation-1", assignee_id="agent-1")

    assert result["status"] == "success"
    assert stub.calls == [
        ("GET", "/conversations/conversation-1"),
        ("POST", "/conversations/conversation-1/assignments", {"assignee_id": "agent-1", "bot_handoff": True, "open_on_assignment": True}),
        (
            "POST",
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


@pytest.mark.asyncio
async def test_transfer_preserves_existing_human_assignment(monkeypatch):
    calls = []

    class Client:
        async def get(self, endpoint):
            calls.append(("GET", endpoint))
            return {"status": "open", "assignee_id": "agent-existing", "team_id": None}

        async def post(self, endpoint, json_data):
            calls.append(("POST", endpoint, json_data))
            raise AssertionError("An existing human assignment must not be replaced")

    monkeypatch.setattr(transfer_module, "EvoCrmClient", Client)
    tool = transfer_module.create_transfer_to_human_tool()
    result = await tool.func(conversation_id="conversation-1", team_id="support")

    assert result["status"] == "error"
    assert result["assignee_id"] == "agent-existing"
    assert calls == [("GET", "/conversations/conversation-1")]


@pytest.mark.asyncio
async def test_transfer_deduplicates_open_conversation_at_requested_destination(monkeypatch):
    calls = []

    class Client:
        async def get(self, endpoint):
            calls.append(("GET", endpoint))
            return {"data": {"status": "open", "assignee_id": "agent-1"}}

        async def post(self, endpoint, json_data):
            calls.append(("POST", endpoint, json_data))
            raise AssertionError("A confirmed handoff must not be posted again")

    monkeypatch.setattr(transfer_module, "EvoCrmClient", Client)
    tool = transfer_module.create_transfer_to_human_tool()
    result = await tool.func(conversation_id="conversation-1", assignee_id="agent-1")

    assert result["status"] == "success"
    assert result["terminal_handoff"] is True
    assert calls == [("GET", "/conversations/conversation-1")]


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


def test_queue_confirmation_requires_verified_queue_only_result():
    event = {
        "content": {"parts": [{"function_response": {
            "name": "transfer_to_human",
            "response": {"status": "success", "terminal_handoff": True, "queue_only": True},
        }}]},
    }
    assert _event_has_queue_result(event)
    event["content"]["parts"][0]["function_response"]["response"]["queue_only"] = False
    assert not _event_has_queue_result(event)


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
        async def get(self, endpoint):
            calls.append(endpoint)
            return {"status": "pending"}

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
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_adk_requires_session_binding_and_never_uses_another_conversation(monkeypatch):
    from types import SimpleNamespace

    calls = []

    class Client:
        async def get(self, endpoint):
            calls.append(endpoint)
            return {"data": {"status": "resolved", "team_id": None}}

        async def post(self, endpoint, json_data):
            pytest.fail("Closed or unbound conversation must not be changed")

    monkeypatch.setattr(transfer_module, "EvoCrmClient", Client)
    tool = transfer_module.create_transfer_to_human_tool([{"target_type": "team", "target_id": "support"}])
    for state in ({}, {"conversation_id": None}, {"evoai_crm_data": {"conversation_id": "bound"}}):
        result = await tool.func(conversation_id="generated", tool_context=SimpleNamespace(state=state))
        assert result["status"] == "error"
    assert calls == ["/conversations/bound"]


def test_queue_copy_requires_a_verified_result():
    from src.services.adk.runners.standard_runner import _queue_reply
    payload = {"status": "error", "queue_only": True}
    event = {"content": {"parts": [{"function_response": {"name": "transfer_to_human", "response": payload}}]}}
    assert _event_has_queue_result(event, failed=True)
    assert not _event_has_queue_result(event)
    assert _queue_reply("Já assumiram", False, True).startswith("Não consegui encaminhar")
    assert "das 9h às 20h" in _queue_reply("Retornaremos", True, False)
    assert _queue_reply("normal", False, False) == "normal"


def test_crcn_queue_hours_use_brasilia_including_weekends_and_holidays():
    from datetime import datetime
    from src.services.adk.runners.standard_runner import _queue_reply

    for instant, day in [
        ("2027-01-01T11:59:59+00:00", "hoje"),
        ("2027-01-02T12:00:00+00:00", None),
        ("2027-01-03T22:59:59+00:00", None),
        ("2027-01-03T23:00:00+00:00", "amanhã"),
        ("2027-01-04T00:00:00+00:00", "amanhã"),
        ("2027-01-04T03:00:00+00:00", "hoje"),
    ]:
        now = datetime.fromisoformat(instant)
        reply = _queue_reply("ignored", True, False, now=now)
        assert reply.count("entrou na fila") == 1
        assert "todos os dias, das 9h às 20h" in reply
        assert "Brasília" in reply
        if day:
            assert f"{day} às 9h" in reply and "antecipado" in reply
        else:
            assert "entrará em contato" not in reply
        assert "9h" not in _queue_reply("", False, True, now=now)
        assert _queue_reply("original", False, False, now=now) == "original"
