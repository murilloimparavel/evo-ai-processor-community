import pytest
from google.adk.flows.llm_flows.agent_transfer import _get_transfer_targets
from src.services.adk.agents.llm_agent_builder import _assemble_llm_agent


def agent(name, *children):
    return _assemble_llm_agent({"name": name, "model": "test"}, list(children))


def targets(node):
    return {item.name for item in _get_transfer_targets(node)}


def test_route_changes_without_crossing_unrelated_branches():
    close = agent("subagent_fechamento_crcn")
    booking = agent("subagent_posvenda_booking_crcn")
    sales = agent("subagent_reservas_crcn", close)
    support = agent("subagent_posvenda_crcn", booking)
    root = agent("sofia_orquestradora_crcn", sales, support)
    assert targets(root) == {sales.name, support.name}
    assert targets(support) == {booking.name, root.name}
    assert targets(sales) == {close.name, root.name}
    assert targets(close) == {sales.name}
    assert targets(booking) == {support.name}
    assert close.root_agent is root and booking.root_agent is root
    assert root.find_agent(close.name) is close


def test_unrelated_agents_keep_existing_transfer_scope():
    child = agent("unrelated")
    parent = agent("other", child)
    assert targets(parent) == {child.name}
    assert not targets(child)


def test_transfer_guard_is_per_turn_and_preserves_customer_context():
    from types import SimpleNamespace as NS
    from google.adk.events import Event, EventActions
    from src.services.adk.sofia_routing import guard_internal_transfer

    sales = agent("subagent_reservas_crcn")
    support = agent("subagent_posvenda_crcn")
    root = agent("sofia_orquestradora_crcn", support, sales)
    state = {"unit": "403", "guests": 2, "from": "2027-03-11", "to": "2027-03-14"}
    session = NS(events=[], state=state.copy())
    ctx = NS(session=session, invocation_id="first", _invocation_context=NS(agent=support))
    transfer = NS(name="transfer_to_agent")

    def route(target):
        return guard_internal_transfer(transfer, {"agent_name": target.name}, ctx)

    assert route(sales)["status"] == "blocked"
    assert route(root) is None
    session.events.append(Event(author=support.name, invocation_id="first",
                                actions=EventActions(transfer_to_agent=root.name)))
    ctx._invocation_context.agent = root
    assert route(support)["allowed_targets"] == [sales.name]
    assert route(sales) is None
    assert guard_internal_transfer(NS(name="transfer_to_human"), {}, ctx) is None
    assert guard_internal_transfer(NS(name="buscar_disponibilidade_crcn"), {}, ctx) is None
    ctx.invocation_id = "second"
    assert route(support) is None
    assert session.state == state


@pytest.mark.parametrize("direct", [True, False])
def test_adk_runner_resumes_support_then_returns_to_sofia_without_loop(direct):
    import asyncio
    from google.adk.runners import InMemoryRunner
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types

    root_name = "sofia_orquestradora_crcn"
    support_name = "subagent_posvenda_crcn"
    seen = []

    class Replay(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            seen.append((self.model, str(llm_request.contents)))
            routes = {1: support_name, 3: support_name} if direct else {1: support_name, 3: root_name, 4: support_name}
            target = routes.get(len(seen))
            if target:
                part = types.Part.from_function_call(name="transfer_to_agent", args={"agent_name": target})
            else:
                part = types.Part(text="Cadastro recebido." if len(seen) == 2 else "Verifiquei o 403.")
            yield LlmResponse(content=types.Content(role="model", parts=[part]))

    async def touch(callback_context):
        callback_context.state["touch"] = callback_context.invocation_id

    async def run():
        support = _assemble_llm_agent({
            "name": support_name, "model": Replay(model="support"), "before_agent_callback": touch
        }, [])
        root = _assemble_llm_agent({"name": root_name, "model": Replay(model="root")}, [support])
        runner = InMemoryRunner(agent=root, app_name="qa")
        session = await runner.session_service.create_session(app_name="qa", user_id="test")
        for msg in ["Já preenchi o voucher.", ("Quero uma " if direct else "") + "Nova cotação 403 de 11 a 14 de março para 2 adultos"]:
            content = types.Content(role="user", parts=[types.Part(text=msg)])
            events = [e async for e in runner.run_async(user_id="test", session_id=session.id, new_message=content)]
            assert events[-1].is_final_response()
        if direct:
            ids = [c.id for e in events if e.author == support_name for c in e.get_function_calls()]
            assert len(ids) == 1 and ids[0] and ids[0].startswith("call_")
            assert ids[0] in [r.id for e in events for r in e.get_function_responses()]
        await runner.close()

    asyncio.run(run())
    assert [model for model, _ in seen] == ["root", "support"] + ([] if direct else ["support"]) + ["root", "root"]
    assert "blocked" in seen[-1][1]
    assert "11 a 14 de março para 2 adultos" in seen[-1][1]


def test_support_recognizes_independent_quotes_only():
    from src.services.adk.sofia_routing import independent_quote

    assert independent_quote("Quero consultar só o apartamento 403. Está disponível? Sem reservar.")
    assert independent_quote("É uma nova cotação, sem reserva e sem atendimento humano.")
    assert independent_quote("E o 216 no mesmo condomínio? Valor total e link? Sem reservar.")
    for prefix in ("Não quero", "Quero um atendente e quero", "Quero cancelar e quero",
                   "Vou alterar minha reserva e quero", "Problema urgente, quero"):
        assert not independent_quote(prefix + " uma nova cotação.")
    assert not independent_quote("O apartamento 403 está disponível para check-in?")


def test_state_only_callback_does_not_consume_turn_and_specific_quote_stays_at_root():
    from types import SimpleNamespace as NS
    from google.genai import types
    from google.adk.events import Event
    from src.services.adk.sofia_routing import guard_internal_transfer, route_new_quote

    support = agent("subagent_posvenda_crcn")
    sales = agent("subagent_reservas_crcn")
    root = agent("sofia_orquestradora_crcn", support, sales)
    state = Event(author=support.name, invocation_id="now")
    text = "Agora é uma nova cotação. Quero consultar o 216 do Caldas Novas Flat. Sem reservar."
    ctx = NS(invocation_id="now", session=NS(events=[state]), _invocation_context=NS(agent=support),
             user_content=types.Content(role="user", parts=[types.Part(text=text)]))
    assert route_new_quote(ctx, None).content.parts[0].function_call.args["agent_name"] == root.name
    ctx._invocation_context.agent = root
    args = {"agent_name": sales.name}
    assert guard_internal_transfer(NS(name="transfer_to_agent"), args, ctx)["status"] == "blocked"
    ctx.user_content.parts[0].text = "Quero uma nova cotação para comparar o 216 e o 403."
    assert guard_internal_transfer(NS(name="transfer_to_agent"), args, ctx) is None
