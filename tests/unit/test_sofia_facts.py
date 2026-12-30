from time import time
from types import SimpleNamespace as NS

import pytest
from google.genai import types

from src.services.adk.sofia_facts import current_facts, unit_answer, voucher_answer

REQUEST = "Quero o apartamento 403 do Flat Azul de 11 a 14 de março de 2099 para 2 adultos."
LINK = "https://centraldereservascaldas.com/apartamento/QA123?from=2099-03-11&to=2099-03-14&persons=2"


@pytest.fixture
def quote():
    return dict(periodo=dict(check_in="2099-03-11", check_out="2099-03-14", hospedes=2),
                opcoes=[dict(id="QA123", nome="Apto 403", condominio="Flat Azul",
                             moeda="BRL", valor_total=1200, link_reserva=LINK)])


def test_current_unit(quote):
    answer = unit_answer(REQUEST, quote)
    assert "1.200,00" in answer and LINK in answer


@pytest.mark.parametrize("change", [
    {"nome": "Apto 1403"}, {"condominio": "Outro"}, {"valor_total": -1},
    {"link_reserva": LINK + "0"}, {"moeda": "USD"}, {"link_reserva": "https://example.invalid"},
])
def test_wrong_unit(quote, change):
    quote["opcoes"][0].update(change)
    assert "https" not in unit_answer(REQUEST, quote)


@pytest.mark.parametrize("request_text", [REQUEST.replace("11", "12"), REQUEST.replace("2 adultos", "4 adultos")])
def test_wrong_period_or_people(quote, request_text):
    assert "https" not in unit_answer(request_text, quote)


@pytest.fixture
def lookup():
    return dict(sucesso=True, encontrada=True, reserva=dict(
        status=dict(pode_seguir_para_voucher=True), pagamento=dict(status="pago"),
        dados_da_hospedagem_completos=True, check_in=dict(data="2099-03-11"), check_out=dict(data="2099-03-14"),
        imovel=dict(apartamento="403", condominio="Flat Azul"),
        voucher=dict(code_stays="QA123", url="https://portal.centraldereservascaldas.com/v/QA123")))


@pytest.mark.parametrize("change", [
    {"pagamento": {"status": "parcial"}}, {"status": {"pode_seguir_para_voucher": False}},
    {"dados_da_hospedagem_completos": False}, {"check_in": {"data": "2001-01-01"}},
    {"voucher": {"code_stays": "QA123", "url": "https://example.invalid"}},
])
def test_no_portal_on_invalid_stay(lookup, change):
    lookup["reserva"].update(change)
    assert voucher_answer(lookup, True) is None


def test_explicit_confirmation_only_after_own_question(lookup):
    def event(part):
        return NS(author="support", invocation_id="old", content=types.Content(parts=[part]), timestamp=time())
    question = voucher_answer(lookup)
    assert "https" not in question
    events = [event(types.Part.from_function_response(name="consultar_reserva_crcn", response=lookup)),
              event(types.Part(text=question))]
    ctx = NS(session=NS(events=events), invocation_id="new", user_content=types.Content(parts=[types.Part(text="Sim")]))
    assert "/v/QA123" in current_facts(ctx)
    events[-1].content.parts[0].text = "Quer falar com atendente?"
    assert current_facts(ctx) is None
    events[-1].content.parts[0].text = question
    events[-1].timestamp -= 700
    assert current_facts(ctx) is None
