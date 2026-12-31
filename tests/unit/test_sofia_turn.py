from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from google.adk.events import Event
from google.genai.types import Content, Part

from src.api.a2a_routes import extract_metadata_from_request
from src.services.adk.sofia_public import public_reply, visible_final
from src.services.adk.sofia_turn import scope_queue
from src.services.adk.tools.evo_crm import transfer_to_human as handoff


def tree():
    child = SimpleNamespace(tools=[SimpleNamespace(name="transfer_to_human"), SimpleNamespace(name="lookup")])
    return SimpleNamespace(tools=[], sub_agents=[child]), child


def envelope(cid, uid):
    return {"evoai_crm_data": {"conversation_id": cid, "conversation": {"id": cid}, "contact": {"id": uid}}}


@pytest.mark.parametrize("wrong", ["no_context", "contact", "conversation", "nested", "attachment"])
def test_internal_or_mismatched_turn_has_no_queue_tool(wrong):
    cid, uid = str(uuid4()), str(uuid4())
    meta = envelope(cid, uid)
    if wrong == "no_context":
        meta = {}
    if wrong == "contact":
        uid = str(uuid4())
    if wrong == "conversation":
        cid = str(uuid4())
    if wrong == "nested":
        meta["evoai_crm_data"]["conversation_id"] = str(uuid4())
    if wrong == "attachment":
        meta = extract_metadata_from_request({"message": {"parts": [{"metadata": meta}]}})
    root, child = tree()
    assert scope_queue(root, meta, cid, uid) is None
    assert [tool.name for tool in child.tools] == ["lookup"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", [True, False])
async def test_bound_queue_matches_live_contact_and_ignores_stale_state(monkeypatch, mismatch):
    cid, uid = str(uuid4()), str(uuid4())
    api = AsyncMock()
    monkeypatch.setattr(handoff, "EvoCrmClient", lambda: api)
    api.get.return_value = {"data": {"id": cid, "status": "pending",
                                     "contact": {"id": str(uuid4()) if mismatch else uid}}}
    api.post.return_value = {"data": {"status": "open", "team_id": None, "assignee_id": None}}
    root, child = tree()
    meta = extract_metadata_from_request({"metadata": envelope(cid, uid),
                                          "message": {"metadata": envelope(str(uuid4()), uid)}})
    assert scope_queue(root, meta, cid, uid) == cid
    tool = child.tools[-1]
    assert tool.name == "transfer_to_human"
    declaration = tool._get_declaration()
    # ADK 2 emits JSON Schema. The model still receives no destination or identity fields.
    properties = (declaration.parameters_json_schema["properties"] if declaration.parameters_json_schema
                  else declaration.parameters.properties)
    assert set(properties) == {"reason"}
    result = await tool.func(reason="Suporte", tool_context=SimpleNamespace(state={"conversation_id": "old"}))
    api.get.assert_awaited_once_with(endpoint=f"/conversations/{cid}")
    if mismatch:
        assert result["status"] == "error"
        api.post.assert_not_awaited()
    else:
        assert result["terminal_handoff"]
        api.post.assert_awaited_once_with(endpoint=f"/conversations/{cid}/toggle_status",
                                          json_data={"status": "open", "bot_handoff": True, "queue_only": True, "expected_contact_id": uid})


@pytest.mark.parametrize("note", ["<think>vou aguardar</think>", "EVO_STRUCTURED:{}", "function_response",
                                  "Vou chamar consultar_reserva_crcn", "Não vou responder nesta conversa.",
                                  "I've ended the loop without responding", "Nota interna: aguardar"])
def test_control_payloads_are_not_replies(note):
    assert public_reply("Ainda não recebi o voucher", note) != note


def test_final_text_preserves_only_visible_parts():
    event = Event(author="sofia_orquestradora_crcn", content=Content(role="model", parts=[
        Part(text="interno", thought=True), Part(text="Olá"), Part(text="!")]))
    assert visible_final(event) == "Olá!"
    assert not visible_final(event.model_copy(update={"partial": True}))
    assert not visible_final(event.model_copy(update={"author": "system"}))
    event.content.parts.append(Part.from_function_call(name="lookup", args={}))
    assert not visible_final(event)
