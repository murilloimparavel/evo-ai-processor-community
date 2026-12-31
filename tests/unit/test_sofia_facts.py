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


@pytest.mark.parametrize("period", [
    "11 a 14 de março de 2099", "11/03 a 14/03/2099", "11/03/99 até 14/03/99",
    "11/03/2099 - 14/03/2099", "2099-03-11 a 2099-03-14", "11.03 a 14.03",
    "11 mar a 14 mar 2099", "de 11 até 14/03/2099", "11/03–14/03", "11-03-2099 a 14-03-2099",
])
def test_various_periods(quote, period):
    assert LINK in unit_answer(f"Apto 403 do Flat Azul {period} para 2 adultos", quote)


@pytest.mark.parametrize("period", [
    "12/03 a 14/03/2099", "11 a 13 de março de 2099", "11/03/2098 até 14/03/2099",
    "11/03/2099 - 14/04/2099", "2099-03-11 a 2099-04-14", "31.02 a 14.03",
    "11 mar a 15 mar 2099", "de 11 até 15/03/2099", "11 a 14", "14/03 a 11/03", "amanhã", "12-03-2099 a 14-03-2099",
])
def test_no_quote_on_mismatch(quote, period):
    assert "https" not in unit_answer(f"Apto 403 do Flat Azul {period} para 2 adultos", quote)


@pytest.mark.parametrize("group,total", [
    ("2 adultos e 2 crianças de 5 e 8 anos", 4),
    ("dois adultos e uma criança", 3), ("duas crianças e três adultos", 5),
    ("1 adulto + 1 criança", 2), ("2 adultos, 1 criança e 1 bebê", 4),
    ("4 pessoas, 2 adultos e 2 crianças", 4), ("2 crianças e 3 adultos", 5),
    ("3 hóspedes, 2 adultos e 1 crianca", 3),
])
def test_count_every_guest(quote, group, total):
    message = REQUEST.replace("2 adultos", group)
    quote["periodo"]["hospedes"] = total
    link = LINK.replace("persons=2", f"persons={total}")
    quote["opcoes"][0]["link_reserva"] = link
    assert link in unit_answer(message, quote)
    quote["periodo"]["hospedes"] = total - 1
    quote["opcoes"][0]["link_reserva"] = link.replace(f"persons={total}", f"persons={total - 1}")
    assert "https" not in unit_answer(message, quote)


@pytest.mark.parametrize("group", ["2 adultos e crianças", "2 pessoas, 2 adultos e 1 criança",
                                    "2 adultos ou 3 adultos", "2 adultos e um bebê"])
def test_no_quote_on_unclear_party(quote, group):
    assert "https" not in (unit_answer(REQUEST.replace("2 adultos", group), quote) or "")


@pytest.mark.parametrize("period", ["30/12/2099 a 02/01/2100", "30 dez 2099 até 2 jan 2100",
                                    "30/12 a 02/01/2100", "2099-12-30 a 2100-01-02"])
def test_cross_year(quote, period):
    quote["periodo"].update(check_in="2099-12-30", check_out="2100-01-02")
    url = LINK.replace("2099-03-11", "2099-12-30").replace("2099-03-14", "2100-01-02")
    quote["opcoes"][0]["link_reserva"] = url
    assert url in unit_answer(f"Apto 403 do Flat Azul {period} para um adulto e uma criança", quote)


def test_queue_signal_never_combined_with_success():
    from src.api.a2a_routes import build_a2a_artifacts
    for success in (True, False):
        artifacts = build_a2a_artifacts("ok", terminal_handoff=success, recover_queue=True)
        signals = [part["data"] for item in artifacts for part in item["parts"] if part["type"] == "data"]
        assert signals == [{"terminal_handoff" if success else "sofia_queue_recovery": True}]


@pytest.mark.parametrize("message,blocked", [
    ("Nova cotação de 11 a 13 de dezembro de 2020, sem atendimento humano.", True),
    ("Está disponível de 2020-02-01 a 2020-02-02?", True),
    ("Cotação para 10/01/2020 até 13/01/2020", True),
    ("Quero o recibo da cotação de 11 a 13 de dezembro de 2020", False),
    ("Cotação de 11 a 13 de dezembro de 2099", False),
    ("Cotação de 11 a 13 de dezembro", False),
    ("Cotação de 30/02/2020 a 02/03/2020", False),
    ("Cotação de 11/03/2020 a 14/03/2020 ou 11/03/2099 a 14/03/2099", False),
    ("Quero falar com um atendente sobre a cotação de 11/03/2020 a 14/03/2020", False),
])
def test_expired_quote(message, blocked):
    from src.services.adk.sofia_facts import expired_quote
    assert expired_quote(message) is blocked


@pytest.mark.parametrize("answer,allowed", [
    ("Sim, é essa mesmo", True), ("Isso mesmo!", True), ("Sim, pode mandar o link", True),
    ("Sim, pode me enviar o link, por favor.", True), ("É essa mesma", True),
    ("Sim?", False), ("Não é essa", False), ("Sim, mas é de outra pessoa", False),
    ("Sim, quero cancelar", False), ("Pode mandar o link?", False),
])
def test_s1_voucher_confirmation(lookup, answer, allowed):
    events = [NS(author="support", invocation_id="lookup", timestamp=time(), content=types.Content(parts=[part]))
              for part in (types.Part.from_function_response(name="consultar_reserva_crcn", response=lookup),
                           types.Part(text=voucher_answer(lookup)))]
    ctx = NS(session=NS(events=events), invocation_id="next",
             user_content=types.Content(parts=[types.Part(text=answer)]))
    assert ((current_facts(ctx) or "").count("/v/QA123") == 1) is allowed
    events[-1].author = "human_agent"
    assert current_facts(ctx) is None


def test_catalog_alias_must_be_corroborated_and_unique(quote):
    item = quote["opcoes"][0]
    item.update(condominio="FLAT AZUL (EXPRESS)", nome="Flat Azul - Apto 403")
    assert LINK in unit_answer(REQUEST, quote)
    assert LINK not in unit_answer(REQUEST.replace("Azul", "Azul (Sul)"), quote)
    quote["opcoes"].append(dict(item, condominio="FLAT AZUL (SUL)"))
    assert LINK not in unit_answer(REQUEST, quote)
    quote["opcoes"].pop()
    item["nome"] = "Apto 403"
    assert LINK not in unit_answer(REQUEST, quote)


def test_missing_price_allows_only_requested_verified_listing(quote):
    item = quote["opcoes"][0]
    item["valor_total"] = None
    message = REQUEST + " Pode mandar o link?"
    reply = unit_answer(message, quote)
    assert LINK in reply and "precisam ser confirmados" in reply
    assert "R$" not in reply and "está disponível" not in reply
    assert LINK not in unit_answer(REQUEST, quote)
    assert LINK not in unit_answer(REQUEST + " Não quero o link.", quote)
    item["link_reserva"] = LINK + "0"
    assert "https" not in unit_answer(message, quote)
