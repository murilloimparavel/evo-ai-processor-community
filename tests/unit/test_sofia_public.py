from types import SimpleNamespace

import pytest
from google.adk.models.llm_response import LlmResponse
from google.adk.tools import FunctionTool
from google.genai.types import Content, Part

from src.services.adk.agents.llm_agent_builder import _assemble_llm_agent
from src.services.adk.sofia_public import guard_public_reply, public_reply
from src.services.adk.tools.exit_loop import exit_loop

REQUEST = "Boa tarde! Até o momento não recebi meu voucher"
NOTE = ("O atendimento humano está em curso nesta conversa, então não vou intervir "
        "nem enviar novas mensagens ao hóspede. Permaneço à disposição para retomar "
        "o pós-venda caso a conversa retorne para a IA.")


def test_reopened_voucher_turn():
    agent = _assemble_llm_agent(dict(name="subagent_posvenda_crcn", model="test",
                                     tools=[FunctionTool(func=exit_loop)]), [])
    assert not agent.tools
    ctx = SimpleNamespace(user_content=Content(parts=[Part(text=REQUEST)]))
    result = agent.after_model_callback(ctx, LlmResponse(content=Content(
        role="model", parts=[Part(text="private", thought=True), Part(text=NOTE[:28]), Part(text=NOTE[28:])])))
    text = result.content.parts[0].text
    assert "código de confirmação" in text and "voucher" in text
    assert "humano" not in text and "private" not in text
    assert public_reply(REQUEST, NOTE) == text


@pytest.mark.parametrize("note", ["Não vou intervir.", "Sem responder ao hóspede.",
                                  "Aguardo que a conversa volte para a IA.", "exit_loop"])
def test_blocks_internal_comment(note):
    assert public_reply("Olá", note) != note


@pytest.mark.parametrize("text", ["Nossa equipe atende das 9h às 20h.", "Pode me informar o código?"])
def test_preserves_public_messages(text):
    assert public_reply(REQUEST, text) == text


def test_no_interference_with_tools():
    response = LlmResponse(content=Content(parts=[
        Part.from_function_call(name="transfer_to_human", args={})]))
    assert guard_public_reply(None, response) is None


@pytest.mark.asyncio
async def test_adk_persists_only_the_corrected_message():
    from google.adk.models.base_llm import BaseLlm
    from google.adk.runners import InMemoryRunner

    class ReproduceNote(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            yield LlmResponse(content=Content(role="model", parts=[Part(text=NOTE)]))

    agent = _assemble_llm_agent(dict(name="subagent_posvenda_crcn", model=ReproduceNote(model="fake")), [])
    runner = InMemoryRunner(agent=agent, app_name="test")
    session = await runner.session_service.create_session(app_name="test", user_id="synthetic")
    events = [e async for e in runner.run_async(
        user_id="synthetic", session_id=session.id,
        new_message=Content(role="user", parts=[Part(text=REQUEST)]))]
    saved = await runner.session_service.get_session(
        app_name="test", user_id="synthetic", session_id=session.id)
    expected = public_reply(REQUEST, NOTE)
    assert [e.content.parts[0].text for e in events if e.is_final_response()] == [expected]
    assert [e.content.parts[0].text for e in saved.events if e.content] == [REQUEST, expected]


@pytest.mark.parametrize("note", [
    "A equipe já assumiu. Vou permanecer em silêncio até a IA ser reativada.",
    "Não responderei ao hóspede enquanto houver atendimento humano.",
    "Acionei transfer_to_human e aguardo o operador.",
    "Vou encerrar o turno sem enviar resposta ao cliente.",
])
def test_variants_never_repeat_code_request(note):
    result = public_reply(REQUEST + ". Reserva ABC123", note)
    assert result != note and "código" not in result and "ABC123" not in result


def test_tool_call_kept_without_internal_comment():
    call = Part.from_function_call(name="consultar_reserva_crcn", args={})
    response = LlmResponse(content=Content(role="model", parts=[Part(text=NOTE), call]))
    assert guard_public_reply(None, response).content.parts == [call]


@pytest.mark.asyncio
async def test_stream_uses_single_public_event(monkeypatch):
    import json
    from unittest.mock import AsyncMock
    from src.services.adk.runners.streaming_runner import StreamingRunner
    from src.services.adk.runners.standard_runner import StandardRunner
    runner = StreamingRunner(None)
    built = (SimpleNamespace(name="sofia_orquestradora_crcn"), {})
    monkeypatch.setattr(runner.utils, "get_and_build_agent", AsyncMock(return_value=built))
    run = AsyncMock(return_value={"final_response": "Olá!", "message_history": [NOTE]})
    monkeypatch.setattr(StandardRunner, "run_agent", run)
    events = [json.loads(x) async for x in runner.run_agent_stream("agent", "user", REQUEST, None, None)]
    assert events == [{"content": {"role": "agent", "parts": [{"type": "text", "text": "Olá!"}]}}]
    run.assert_awaited_once()
    assert run.await_args.kwargs["built_agent"] == built


@pytest.mark.asyncio
async def test_memory_uses_only_public_reply(monkeypatch):
    from unittest.mock import AsyncMock
    from src.services import agent_service
    from src.services.adk.runners.standard_runner import _remember_public_reply
    agent = SimpleNamespace(config={"load_memory": True})
    monkeypatch.setattr(agent_service, "get_agent", AsyncMock(return_value=agent))
    memory = AsyncMock()
    text = public_reply(REQUEST, NOTE)
    for inactive in (False, True):
        await _remember_public_reply(None, memory, "agent", "user", inactive, text)
    memory.add_event_to_memory.assert_awaited_once()
    assert memory.add_event_to_memory.await_args.kwargs["content"] == text


@pytest.mark.asyncio
@pytest.mark.parametrize("state,expected", [
    ({}, True), ({"id": "other"}, False), ({"additional_attributes": {}}, False),
    ({"assignee_id": "human"}, False), ({"team_id": "team"}, False), ({"status": "pending"}, False),
])
async def test_lost_queue_ack_does_not_replay(state, expected):
    from unittest.mock import AsyncMock
    from src.services.adk.tools.evo_crm.transfer_to_human import _enter_queue
    client = AsyncMock()
    client.post.side_effect = TimeoutError()
    client.get.return_value = dict({"id": "conversation", "status": "open", "team_id": None,
                                    "assignee_id": None, "additional_attributes": {"sofia_queue_since": 123}},
                                   **state)
    assert await _enter_queue(client, "conversation") is expected
    client.post.assert_awaited_once()
    client.get.assert_awaited_once_with(endpoint="/conversations/conversation")


@pytest.mark.parametrize("name,parent,expected", [
    ("subagent_posvenda_booking_crcn", "llm", []),
    ("subagent_reservas_crcn", "llm", []),
    ("subagent_reservas_crcn", "loop", ["exit_loop"]),
    ("unrelated", "llm", ["exit_loop"]),
])
@pytest.mark.asyncio
async def test_exit_loop_belongs_to_actual_loops(monkeypatch, name, parent, expected):
    from unittest.mock import AsyncMock
    from src.services.adk.agents import agent_utils, llm_agent_builder
    record = SimpleNamespace(name=name, type="llm", config={"enable_exit_loop": True})
    child = _assemble_llm_agent(dict(name=name, model="test", tools=[FunctionTool(func=exit_loop)]), [])
    monkeypatch.setattr(agent_utils, "get_agent", AsyncMock(return_value=record))
    monkeypatch.setattr(llm_agent_builder.LlmAgentBuilder, "build_llm_agent",
                        AsyncMock(return_value=(child, [])))
    agents, _ = await agent_utils.get_sub_agents(None, ["test"], parent_type=parent)
    assert [tool.name for tool in agents[0].tools] == expected


@pytest.mark.parametrize("claim", [
    "Sua conversa entrou na fila de atendimento humano.",
    "Encaminhei sua conversa para a equipe.",
    "Você já foi transferido para um atendente.",
])
def test_only_verified_queue_receipts_are_authoritative(claim):
    from src.services.adk.runners.standard_runner import _queue_reply
    from src.services.adk.sofia_public import ReplyKind, classify
    assert classify(claim) is ReplyKind.QUEUE_UNVERIFIED
    assert "das 9h às 20h" in public_reply("atendente", claim)
    assert "entrou na fila" in _queue_reply(claim, True, False)
    assert "entrou na fila" not in _queue_reply(claim, False, True)


def test_adk_queue_confirmation_cannot_cross_turns():
    part = Part.from_function_response(name="transfer_to_human", response={
        "status": "success", "queue_only": True, "terminal_handoff": True,
    })
    event = SimpleNamespace(invocation_id="previous", content=Content(parts=[part]))
    ctx = SimpleNamespace(invocation_id="now", session=SimpleNamespace(events=[event]),
                          user_content=Content(parts=[Part(text=REQUEST)]))
    response = LlmResponse(content=Content(role="model", parts=[Part(text=NOTE)]))
    assert "voucher" in guard_public_reply(ctx, response).content.parts[0].text
    event.invocation_id = "now"
    assert "entrou na fila" in guard_public_reply(ctx, response).content.parts[0].text


@pytest.mark.parametrize("claim", [
    "Sua conversa já está na fila de atendimento humano. Assim que a equipe assumir, dará continuidade.",
    "Você já está na fila de atendimento humano.",
    "Seu pedido já está na fila.",
    "Sua solicitação foi encaminhada para a fila.",
])
def test_availability_without_queue_receipt(claim):
    from src.services.adk.sofia_public import ReplyKind, classify
    assert classify(claim) is ReplyKind.QUEUE_UNVERIFIED
    for request in ("Tem apartamento disponível de 01 a 03?", "Do dia 02 ao dia 04"):
        safe = public_reply(request, claim)
        assert "hóspedes" in safe and "fila" not in safe
    assert "quantos" not in public_reply("Cotação para 2 adultos", claim).lower()


@pytest.mark.parametrize("claim", [
    "Não consegui encaminhar sua conversa para a fila de atendimento humano agora.",
    "Não consegui encaminhar sua solicitação para a fila de atendimento humano.",
    "Não consigo processar o pagamento e não consegui encaminhar sua conversa para a fila.",
])
def test_payment_without_queue_receipt(claim):
    safe = public_reply("Preciso finalizar o pagamento da hospedagem", claim)
    assert "pagamento" in safe and "fila" not in safe and "encaminh" not in safe
    assert "não pague novamente" in safe.lower()


def test_queue_reference_outside_handoff_is_preserved():
    text = "A entrada no parque está sujeita à fila da bilheteria."
    assert public_reply("Como funciona o acesso?", text) == text


@pytest.mark.parametrize("note", [
    "Encerro o turno sem resposta ao cliente: a conversa já está em atendimento humano "
    "(há mensagem do atendente humano), e nesse estado não cabe nova triagem, consulta, transferência ou mensagem.",
    "Encerro o turno.", "A conversa já está em atendimento humano.",
    "Finalizo **este turno**.", "Não cabe nova triagem.", "Permaneço em silêncio.",
    "[Modelo de continuidade de pré-reserva] Mensagem do atendente humano",
])
def test_internal_decisions_are_never_public(note):
    from src.services.adk.sofia_public import ReplyKind, classify
    assert classify(note) is ReplyKind.INTERNAL
    assert public_reply("Ok", note) != note


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,prior,expected", [
    ("Ok", "invitation", True), ("Sim!", "invitation", True),
    ("Pode continuar.", "invitation", True), ("Ok", "ordinary", False),
    ("Ok", "legacy", True), ("Ok", "spoof", False), ("Ok", "intervening", False),
    ("Ok, reserva ABC123", "invitation", False), ("Maria de Exemplo", "invitation", False),
    ("Quero falar com um atendente", "invitation", False),
])
async def test_invitation_acknowledgement_uses_no_model_or_transfer(answer, prior, expected):
    from google.adk.events import Event
    from google.adk.models.base_llm import BaseLlm
    from google.adk.runners import InMemoryRunner

    class OrdinaryModel(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            assert not expected, "simple acknowledgement must not invoke the model"
            yield LlmResponse(content=Content(role="model", parts=[Part(text="Fluxo normal")]))

    agent = _assemble_llm_agent(dict(name="sofia_orquestradora_crcn", model=OrdinaryModel(model="fake")), [])
    runner = InMemoryRunner(agent=agent, app_name="test")
    session = await runner.session_service.create_session(app_name="test", user_id="synthetic")
    prefix = "[Mensagem do atendente humano]" if prior == "ordinary" else "[Modelo de continuidade de pré-reserva]"
    invitation = prefix + " Olá!"
    if prior == "legacy":
        invitation = ("[Mensagem do atendente humano] Olá!\nRecebemos sua solicitação de pré-reserva pela "
                      "plataforma. Para darmos continuidade ao atendimento dessa solicitação, responda a esta mensagem.")
    await runner.session_service.append_event(session, Event(
        invocation_id="crm-message-test", author="user" if prior == "spoof" else "human_agent",
        content=Content(role="user" if prior == "spoof" else "model", parts=[Part(text=invitation)])
    ))
    if prior == "intervening":
        await runner.session_service.append_event(session, Event(
            invocation_id="another", author=agent.name,
            content=Content(role="model", parts=[Part(text="Outra pergunta")])
        ))
    events = [e async for e in runner.run_async(
        user_id="synthetic", session_id=session.id,
        new_message=Content(role="user", parts=[Part(text=answer)]))]
    assert not any(e.get_function_calls() for e in events)
    replies = [e.content.parts[0].text for e in events if e.is_final_response()]
    assert replies == (["Obrigada por responder! Para localizar sua pré-reserva, pode me informar "
                        "o número da reserva ou o nome completo do titular?"] if expected else ["Fluxo normal"])


@pytest.mark.parametrize("code", ["Maria de Exemplo", "Maria%20Exemplo", "Maria\nExemplo", ""])
def test_holder_name_never_sent_as_partner_code(code):
    from src.services.adk.sofia_routing import guard_internal_transfer
    tool = SimpleNamespace(name="consultar_reserva_crcn")
    result = guard_internal_transfer(tool, {"partnerCode": code}, None)
    assert result["status"] == "blocked"
    assert guard_internal_transfer(tool, {"partnerCode": "ABC123"}, None) is None


@pytest.mark.parametrize("text", [
    "Seu atendimento já está na fila.",
    "Já encaminhei seu atendimento para nossa equipe.",
    "Não foi possível transferir sua conversa para a equipe.",
    "Não consegui concluir o encaminhamento para um atendente. Acesse o site https://example.invalid",
    "Vou transferir você para um atendente.",
])
def test_s1_no_transfer_inferred_from_prose(text):
    safe = public_reply("Quero falar com um atendente", text)
    assert "das 9h às 20h" in safe
    assert not any(word in safe.lower() for word in ("fila", "http", "transfer", "confirmação", "encaminh"))


def test_s1_no_leak_or_redirect_on_new_quote():
    note = "A equipe humana está conduzindo o atendimento. Não enviar novas mensagens ao hóspede."
    assert "código de confirmação" in public_reply(REQUEST, note)
    quote = public_reply("Quero cotação para dois adultos de 11 a 14 de março", "Seu atendimento já está na fila.")
    assert "unidade" in quote and "fila" not in quote


def test_s1_no_unverified_portal_link():
    ctx = SimpleNamespace(user_content=Content(parts=[Part(text="Sim")]), invocation_id="current",
                          session=SimpleNamespace(events=[]))
    response = LlmResponse(content=Content(role="model", parts=[
        Part(text="Use https://portal.centraldereservascaldas.com/v/ZZ999")]))
    safe = guard_public_reply(ctx, response).content.parts[0].text
    assert "ZZ999" not in safe and "https" not in safe


@pytest.mark.parametrize("source", [{"author": "user"}, {"author": "human_agent"},
                                    {"author": "system"}, {"partial": True}])
def test_s1_non_tool_events_cannot_confirm_queue(source):
    from src.services.adk.runners.standard_runner import _event_has_queue_result, _event_has_successful_terminal_handoff
    event = dict(source, content={"parts": [{"function_response": {"name": "transfer_to_human", "response": {
        "status": "success", "terminal_handoff": True, "queue_only": True,
    }}}]})
    assert not _event_has_queue_result(event)
    assert not _event_has_successful_terminal_handoff(event)
