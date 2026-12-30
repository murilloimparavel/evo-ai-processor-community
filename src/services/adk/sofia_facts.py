"""Render only verified, current Search results for narrow, unambiguous intents."""
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo


def _stay(start, end):
    try:
        return datetime.now(ZoneInfo("America/Sao_Paulo")).date() <= date.fromisoformat(start) < date.fromisoformat(end)
    except (TypeError, ValueError):
        return False


def unit_answer(message, data):
    unit = re.search(r"\b(?:apartamento|apto|unidade|flat)\s*(\d{2,5})\b", message, re.I)
    if not unit or re.search(r"\b(?:comparar|alternativas|outras|outros|ou)\b", message, re.I):
        return None
    period = data.get("periodo") or {}
    if not isinstance(period, dict) or not isinstance(data.get("opcoes"), list):
        return None
    start, end, people = (period.get(k) for k in ("check_in", "check_out", "hospedes"))
    if not _stay(start, end) or type(people) is not int or people < 1:
        return "Quais datas de entrada e saída e quantos hóspedes devo consultar?"
    guests = re.search(r"\b(\d+) (?:adultos?|pessoas?|hóspedes?)\b", message, re.I)
    dates = re.search(r"\b(\d{1,2})\s+a\s+(\d{1,2}) de (\w+) de (\d{4})\b", message, re.I)
    months = "janeiro fevereiro março abril maio junho julho agosto setembro outubro novembro dezembro".split()
    if guests and int(guests[1]) != people:
        return "O número de hóspedes da consulta divergiu do pedido. Pode confirmar o total de pessoas?"
    if dates and dates[3].lower() in months:
        month = months.index(dates[3].lower()) + 1
        expected = tuple(f"{dates[4]}-{month:02}-{int(day):02}" for day in dates.group(1, 2))
        if (start, end) != expected:
            return "O período retornado divergiu do pedido. Pode confirmar as datas de entrada e saída?"
    matches = []
    for item in data["opcoes"]:
        if not isinstance(item, dict):
            continue
        name, building = item.get("nome"), item.get("condominio")
        if not isinstance(name, str) or not isinstance(building, str) or not building.strip():
            continue
        if building.casefold() not in message.casefold() or not re.search(r"\b" + unit[1] + r"\b", name):
            continue
        matches.append(item)
    if len(matches) != 1:
        return "Não consegui identificar essa unidade com segurança nas opções retornadas. Pode confirmar o condomínio e o número?"
    item = matches[0]
    code = item.get("id")
    url = f"https://centraldereservascaldas.com/apartamento/{code}?from={start}&to={end}&persons={people}"
    price = item.get("valor_total")
    if (not re.fullmatch(r"[A-Za-z0-9_-]+", str(code or "")) or item.get("link_reserva") != url
            or item.get("moeda") != "BRL" or type(price) not in (int, float) or not 0 < price < float("inf")):
        return "Não consegui validar o valor e o link dessa unidade. Posso consultar novamente?"
    amount = f"{price:,.2f}".translate(str.maketrans(",.", ".,"))
    dates = " a ".join(date.fromisoformat(d).strftime("%d/%m/%Y") for d in (start, end))
    label = "hóspede" if people == 1 else "hóspedes"
    return (f"O apartamento {unit[1]} do {building} está disponível de {dates} para {people} "
            f"{label}. Total de R$ {amount}.\n{url}")


def voucher_answer(data, confirmed=False):
    reservation = data.get("reserva")
    if not isinstance(reservation, dict) or data.get("encontrada") is not True:
        return None
    fields = [reservation.get(k) for k in ("status", "pagamento", "imovel", "check_in", "check_out", "voucher")]
    if not all(isinstance(v, dict) for v in fields):
        return None
    status, payment, unit, arrival, departure, voucher = fields
    code = voucher.get("code_stays")
    url = f"https://portal.centraldereservascaldas.com/v/{code}"
    start, end = arrival.get("data"), departure.get("data")
    if (status.get("pode_seguir_para_voucher") is not True or payment.get("status") != "pago"
            or reservation.get("dados_da_hospedagem_completos") is not True
            or not _stay(start, end) or not re.fullmatch("[A-Z0-9]{5}", str(code or ""))
            or voucher.get("url") != url or not unit.get("apartamento") or not unit.get("condominio")):
        return None
    if confirmed:
        return (f"Seu código Stays é {code}. Se ainda não cadastrou os hóspedes, use o portal da reserva:\n"
                f"{url}\nSe já preencheu, não precisa repetir. Esse link é para o cadastro, não é o voucher emitido.")
    return (f"Encontrei a reserva em {unit['condominio']}, {unit['apartamento']}, de "
            f"{date.fromisoformat(start):%d/%m/%Y} a {date.fromisoformat(end):%d/%m/%Y}. É essa a sua reserva?")


def current_facts(ctx):
    import time
    message = " ".join(p.text for p in ctx.user_content.parts or [] if p.text).strip()
    confirm = re.fullmatch(r"(?:sim|exato|confirmo|isso|é essa|sim,? é essa)[.! ]*", message, re.I)
    previous = None
    for event in reversed(ctx.session.events):
        if event.author == "user" and event.invocation_id != ctx.invocation_id:
            break
        if event.author in ("user", "system") or not event.content:
            if previous:
                break
            continue
        parts = event.content.parts or []
        if event.invocation_id != ctx.invocation_id:
            if not confirm or not 0 <= time.time() - event.timestamp <= 600:
                break
            if not previous:
                previous = (event.invocation_id, "".join(p.text or "" for p in parts if not p.thought))
                continue
            if previous[0] != event.invocation_id:
                break
        responses = [p.function_response for p in parts if p.function_response]
        if not responses:
            continue
        if len(responses) != 1:
            return None
        result = responses[0]
        data = result.response
        if not isinstance(data, dict) or data.get("sucesso") is not True:
            return None
        if result.name == "consultar_reserva_crcn":
            if previous and previous[1] and previous[1] == voucher_answer(data):
                return voucher_answer(data, confirmed=True)
            if not previous and re.search(r"\bvoucher\b", message, re.I) and not re.search(
                r"cancel|alterar|reembolso|pagamento|atendente|humano|já preenchi", message, re.I
            ):
                return voucher_answer(data)
        if not previous and result.name in ("buscar_disponibilidade_crcn", "consultar_imovel_escolhido_crcn"):
            return unit_answer(message, data)
        return None
