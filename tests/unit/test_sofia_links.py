from types import SimpleNamespace as Obj

import pytest
from google.adk.models.llm_response import LlmResponse
from google.genai.types import Content, Part

from src.services.adk.sofia_public import guard_public_reply

URL = "https://www.centraldereservascaldas.com.br/customer/pt/booking?id=LG16J&from=2027-02-02&to=2027-02-04&persons=4"
DETAILS = "consultar_detalhes_acomodacao_crcn"
FACT = "A roupa de cama não está incluída. Há aluguel."


def run(message, answer, previous=URL, tools=(DETAILS,)):
    events = [Obj(author="sofia", invocation_id="before", content=Content(parts=[Part(text=previous)]))]
    for name in tools:
        part = Part.from_function_response(name=name, response={"result": "ok"})
        events.append(Obj(author="sofia", invocation_id="now", content=Content(parts=[part])))
    ctx = Obj(invocation_id="now", session=Obj(events=events), user_content=Content(parts=[Part(text=message)]))
    res = LlmResponse(content=Content(parts=[Part(text=answer)]))
    return (guard_public_reply(ctx, res) or res).content.parts[0].text


@pytest.mark.parametrize("caption", ["Link do apartamento:", "Segue o link do Eldorado Flat 706 B2:", ""])
@pytest.mark.parametrize("message", ["Tem roupa de cama?", "Vi no link " + URL + " e o enxoval?", "Tem estacionamento?"])
def test_drop_only_repeated_offer(message, caption):
    assert run(message, FACT+"\n\n"+caption+"\n"+URL) == FACT


@pytest.mark.parametrize("message", ["Reenvie o link", "Tem enxoval? Me manda o link também.",
                                     "Nova cotação com estacionamento", "Como recebo o voucher?"])
def test_keep_requested_or_distinct_turn(message):
    assert run(message, URL) == URL


def test_no_change_without_evidence_or_with_fresh_offer():
    for tools in ((), (DETAILS, "buscar_disponibilidade_crcn"), ("consultar_reserva_crcn",)):
        assert run("Tem enxoval?", URL, tools=tools) == URL
    assert run("Tem enxoval?", URL, previous=URL+"0") == URL
    assert run("Tem enxoval?", FACT+" "+URL) == FACT


def test_direct_reference_routes_once():
    from src.services.adk.sofia_links import detail_action

    parent = Obj(name="subagent_posvenda_crcn", tools=[Obj(name=DETAILS)])
    child = Obj(name="subagent_manutencao_crcn", parent_agent=parent, disallow_transfer_to_parent=False, tools=[])
    text = "Vi no link https://centraldereservascaldas.com/apartamento/LG16J . Tem roupa de cama? Sem reservar."
    assert detail_action(child, text, []) == ("transfer_to_agent", {"agent_name": parent.name})
    assert detail_action(parent, text, []) == (DETAILS, {"listingId": "LG16J"})
    event = Obj(content=Content(parts=[Part.from_function_call(name=DETAILS, args={})]))
    assert detail_action(parent, text, [event]) is None
    for other in [text+" Paguei e não recebi", text+" Quero atendente", text+" "+URL,
                  text.replace(".com/", ".com.exemplo/"), text+" Quero nova cotação"]:
        assert detail_action(parent, other, []) is None


def test_url_in_question_and_caption_with_blank_line():
    pasted = 'https://centraldereservascaldas.com/apartamento/LG16J'
    assert run("Vi no link "+pasted+" . Tem roupa de cama?", FACT+"\n\n"+pasted) == FACT
    assert run("Tem enxoval?", FACT+"\n\nLink do Eldorado:\n\n"+URL) == FACT


def test_only_completed_detail_restricts_this_generation():
    from google.adk.models.llm_request import LlmRequest
    from google.genai.types import Tool
    from src.services.adk.sofia_links import finish_detail_turn

    for msg, success, closed in [('Tem roupa de cama?', True, True), ('Tem enxoval?', False, False),
                                 ('E o enxoval? Quero atendente.', True, False),
                                 ('Paguei o enxoval e não recebi.', True, False),
                                 ('Tem enxoval? Manda o link.', True, False)]:
        req = LlmRequest()
        req.config.tools = [Tool()]
        original = req.config
        part = Part.from_function_response(name=DETAILS, response={'sucesso': success, 'textos': {'descricao': FACT}})
        finish_detail_turn(req, msg, [Obj(content=Content(parts=[part]))])
        assert (req.config.tools is None) == closed
        assert original.tools
