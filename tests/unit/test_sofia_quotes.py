from datetime import date

from src.services.adk.sofia_quotes import SOFIA, commercial_reply


def reply(message, text, agent=SOFIA, plain=True):
    return commercial_reply(agent, message, text, plain_text=plain, today=date(2026, 12, 29))


def test_reopened_greeting_never_reissues_quote():
    old = "As opções de 11/12 a 13/12/2026 seguem válidas. R$ 315"
    assert reply("oi", old) == "Olá! Como posso te ajudar hoje?"
    assert "já passou" in reply("Ainda vale?", old)
    assert reply("oi", old, "outro") == old


def test_past_link_and_calendar_boundary():
    for value in ["2026-12-11", "2026-12-29", "2027-01-01"]:
        url = "https://example.invalid/?from=" + value + "&to=2027-01-03"
        assert (reply("preço?", url) == url) == (value >= "2026-12-29")


def test_preserve_history_group_and_media():
    history = "Sua estadia foi de 11/12 a 13/12/2026."
    assert reply("Quando foi?", history) == history
    assert reply("Oi!\n\nPreciso de manutenção", "Qual unidade?") == "Qual unidade?"
    assert reply("oi", "Recebi o áudio", plain=False) == "Recebi o áudio"


def test_adk_before_history_preserves_tools_and_blocks_historical_offer():
    from types import SimpleNamespace
    from google.adk.models.llm_response import LlmResponse
    from google.genai.types import Content, Part, FunctionCall
    from src.services.adk.sofia_quotes import guard_model_quote

    ctx = SimpleNamespace(user_content=Content(parts=[Part(text="oi")]))
    result = LlmResponse(content=Content(role="model", parts=[
        Part(text="R$ 315"), Part(text=" https://example.invalid/?from=2020-01-01")
    ]))
    safe = guard_model_quote(ctx, result)
    assert safe.content.parts[0].text == "Olá! Como posso te ajudar hoje?"
    assert safe.content.role == "model"
    result.content.parts.append(Part(function_call=FunctionCall(name="transfer_to_human")))
    assert guard_model_quote(ctx, result) is None


def test_entry_and_past_payment():
    assert "já passou" in reply("Tem vaga?", "Entrada em 11/12/2026, R$ 300.")
    paid = "Valor pago de 11/12 a 13/12/2026: R$ 300."
    assert reply("Quanto paguei?", paid) == paid


def test_adk_session_records_only_safe_greeting():
    import asyncio
    from google.adk.agents import LlmAgent
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import InMemoryRunner
    from google.genai.types import Content, Part
    from src.services.adk.sofia_quotes import guard_model_quote

    class SyntheticModel(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            yield LlmResponse(content=Content(role="model", parts=[
                Part(text="As opções seguem válidas. R$ 315 https://example.invalid/?from=2020-01-01")
            ]))

    async def simulate():
        agent = LlmAgent(name=SOFIA, model=SyntheticModel(model="synthetic"),
                         after_model_callback=guard_model_quote)
        runner = InMemoryRunner(agent=agent, app_name="isolated")
        session = await runner.session_service.create_session(app_name="isolated", user_id="test")
        async for _ in runner.run_async(user_id="test", session_id=session.id,
                                        new_message=Content(role="user", parts=[Part(text="oi")])):
            pass
        stored = await runner.session_service.get_session(
            app_name="isolated", user_id="test", session_id=session.id
        )
        assert [e.content.parts[0].text for e in stored.events if e.content and e.author == SOFIA] == [
            "Olá! Como posso te ajudar hoje?"
        ]

    asyncio.run(simulate())
