from types import SimpleNamespace

import pytest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import InMemoryRunner
from google.genai.types import Content, Part

from src.services.adk.agents.llm_agent_builder import _assemble_llm_agent
from src.services.adk.sofia_public import AMENITY_RULE, guard_public_reply

QUESTION = "Oi\n\nQuero saber do estacionamento"
DEAD_END = "Essa informação não consta na sua reserva. Não consigo confirmar a disponibilidade de vaga."


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["subagent_posvenda_crcn", "subagent_posvenda_booking_crcn"])
async def test_parking_continues_in_memory(name):
    class MissingRule(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            assert AMENITY_RULE.strip() in llm_request.config.system_instruction
            yield LlmResponse(content=Content(role="model", parts=[Part(text=DEAD_END)]))

    agent = _assemble_llm_agent(dict(name=name, model=MissingRule(model="fake")), [])
    runner = InMemoryRunner(agent=agent, app_name="test")
    session = await runner.session_service.create_session(app_name="test", user_id="synthetic")
    events = [e async for e in runner.run_async(
        user_id="synthetic", session_id=session.id,
        new_message=Content(role="user", parts=[Part(text=QUESTION)]))]
    replies = [e.content.parts[0].text for e in events if e.is_final_response()]
    assert len(replies) == 1 and "cobrança" in replies[0] and replies[0].endswith("?")
    saved = await runner.session_service.get_session(app_name="test", user_id="synthetic", session_id=session.id)
    assert [e.content.parts[0].text for e in saved.events if e.content] == [QUESTION, *replies]


@pytest.mark.parametrize("message,text", [
    (QUESTION, "O condomínio possui estacionamento rotativo, sujeito a disponibilidade."),
    (QUESTION, "A diária custa R$ 15. Não consigo confirmar a disponibilidade de vaga."),
    (QUESTION, "Qual o nome do condomínio?"),
    ("Tem estacionamento e piscina?", DEAD_END),
    ("Quero falar com uma pessoa", DEAD_END),
])
def test_preserves_details_and_other_requests(message, text):
    ctx = SimpleNamespace(agent_name="subagent_posvenda_crcn", user_content=Content(parts=[Part(text=message)]))
    assert guard_public_reply(ctx, LlmResponse(content=Content(parts=[Part(text=text)]))) is None


def test_sales_prompt_unchanged():
    agent = _assemble_llm_agent(dict(name="subagent_reservas_crcn", model="fake"), [])
    assert AMENITY_RULE not in agent.instruction


@pytest.mark.asyncio
async def test_authorized_parking_rule_is_preserved():
    from google.adk.tools import FunctionTool

    calls = []
    answer = "O condomínio Exemplo tem estacionamento rotativo, sujeito à disponibilidade na chegada."

    async def search_crm_knowledge(query: str) -> dict:
        """Consult published rules for the selected building."""
        calls.append(query)
        return {"rule": answer}

    class ConsultRule(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            if not calls:
                part = Part.from_function_call(name="search_crm_knowledge",
                                               args={"query": "Condomínio Exemplo estacionamento"})
            else:
                result = llm_request.contents[-1].parts[0].function_response
                part = Part(text=result.response["rule"])
            yield LlmResponse(content=Content(role="model", parts=[part]))

    agent = _assemble_llm_agent(dict(name="subagent_posvenda_crcn", model=ConsultRule(model="fake"),
                                     tools=[FunctionTool(func=search_crm_knowledge)]), [])
    runner = InMemoryRunner(agent=agent, app_name="test")
    session = await runner.session_service.create_session(app_name="test", user_id="synthetic")
    events = [e async for e in runner.run_async(
        user_id="synthetic", session_id=session.id,
        new_message=Content(role="user", parts=[Part(text="Como funciona o estacionamento do Condomínio Exemplo?")]))]
    assert calls == ["Condomínio Exemplo estacionamento"]
    assert [e.content.parts[0].text for e in events if e.is_final_response()] == [answer]
