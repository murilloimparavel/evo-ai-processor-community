from types import SimpleNamespace
from uuid import uuid4
import json

import httpx
import pytest
from google.adk.events import Event
from google.adk.models.base_llm import BaseLlm
from google.adk.runners import InMemoryRunner
from google.genai.types import Content, Part

from src.services.adk.agents.llm_agent_builder import _assemble_llm_agent
from src.services.adk.custom_tools import CustomToolBuilder
from src.services.adk.sofia_holder import BASE, TOOL, ASK, ARRIVAL, DEPARTURE, REPLIES, lookup_reply
from src.services.adk.sofia_turn import scope_queue


class NoModel(BaseLlm):
    async def generate_content_async(self, llm_request, stream=False):
        raise AssertionError("deterministic flow must not invoke a model")
        yield


def build(bound=True):
    cid, uid = str(uuid4()), str(uuid4())
    lookup = CustomToolBuilder()._create_http_tool({
        "name": "consultar_reserva_crcn", "description": "Reserva", "method": "GET",
        "endpoint": BASE + "{partnerCode}", "headers": {"x-reservation-lookup-token": "synthetic"},
        "parameters": {"path_params": {"partnerCode": {"type": "string", "required": True}}}})
    child = _assemble_llm_agent(dict(name="subagent_posvenda_crcn", model=NoModel(model="fake"), tools=[lookup]), [])
    root = _assemble_llm_agent(dict(name="sofia_orquestradora_crcn", model=NoModel(model="fake")), [child])
    meta = {"evoai_crm_data": {"conversation": {"id": cid}, "contact": {"id": uid, "phone_number": "test"}}}
    scope_queue(root, meta if bound else {}, cid, uid)
    return root


def test_holder_lookup_requires_live_crm_binding():
    root = build(False)
    assert not any(t.name == TOOL for a in [root, *root.sub_agents] for t in a.tools)


def test_partner_miss_uses_real_string_wrapper():
    part = Part.from_function_response(name="consultar_reserva_crcn", response={
        "result": json.dumps({"sucesso": True, "encontrada": False, "codigo": "RESERVATION_NOT_FOUND"})})
    event = Event(invocation_id="now", author="subagent_posvenda_crcn", content=Content(parts=[part]))
    ctx = SimpleNamespace(invocation_id="now", session=SimpleNamespace(events=[event]))
    assert lookup_reply(ctx) == ASK
    ctx.invocation_id = "later"
    assert lookup_reply(ctx) is None


@pytest.mark.asyncio
async def test_invitation_holder_dates_and_disambiguation(monkeypatch):
    root = build()
    assert all(sum(t.name == TOOL for t in a.tools) == 1 for a in [root, *root.sub_agents])
    calls = []

    async def post(self, url, *, json, headers):
        assert url == BASE + "by-holder"
        assert headers["x-reservation-lookup-token"] == "synthetic"
        assert json["telefone_crm"] == "test" and json["nome_completo"] == "José Exemplo"
        assert json["entrada"] == "2027-01-11"
        calls.append(json["saida"])
        if not json["saida"]:
            return httpx.Response(200, json={"codigo": "SOLICITAR_SAIDA", "sucesso": True})
        return httpx.Response(200, json={"codigo": "TITULAR_LOCALIZADO", "sucesso": True,
            "encontrada": True, "entrada": json["entrada"], "saida": json["saida"]})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    runner = InMemoryRunner(agent=root, app_name="test")
    session = await runner.session_service.create_session(app_name="test", user_id="synthetic")
    await runner.session_service.append_event(session, Event(
        invocation_id="crm-message-test", author="human_agent",
        content=Content(role="model", parts=[Part(text="[Modelo de continuidade de pré-reserva] Olá!")])))
    async def turn(text):
        events = [e async for e in runner.run_async(
            user_id="synthetic", session_id=session.id, new_message=Content(role="user", parts=[Part(text=text)]))]
        assert all(c.name == TOOL for e in events for c in e.get_function_calls())
        return events[-1].content.parts[0].text

    assert "nome completo" in await turn("Ok")
    assert await turn("José Exemplo") == ARRIVAL
    assert await turn("11/01/2027") == DEPARTURE
    assert await turn("15/01/2027") == REPLIES["TITULAR_LOCALIZADO"]
    assert calls == ["", "2027-01-15"]


@pytest.mark.asyncio
async def test_holder_rejects_invented_identity_or_dates():
    lookup = next(t for t in build().tools if t.name == TOOL)
    event = Event(invocation_id="one", author="user", content=Content(
        role="user", parts=[Part(text="Ana Exemplo, 15/01/2027")]))
    ctx = SimpleNamespace(session=SimpleNamespace(events=[event]))
    for name, start, end in [("Outra Pessoa", "2027-01-15", ""),
                             ("Ana Exemplo", "2027-01-16", ""),
                             ("Ana Exemplo", "2027-01-15", "2027-01-20"),
                             ("Ana Exemplo", "2028-01-15", "")]:
        assert (await lookup.func(name, start, ctx, end))["codigo"] == "DADOS_INCOMPLETOS"
