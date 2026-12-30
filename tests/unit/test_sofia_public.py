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


@pytest.mark.parametrize("text", ["Sua conversa entrou na fila de atendimento humano.",
                                  "Nossa equipe atende das 9h às 20h.", "Pode me informar o código?"])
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
