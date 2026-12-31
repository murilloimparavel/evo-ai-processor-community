"""Render only verified, current Search results for narrow, unambiguous intents."""
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo


def _stay(start, end):
    try:
        return datetime.now(ZoneInfo("America/Sao_Paulo")).date() <= date.fromisoformat(start) < date.fromisoformat(end)
    except (TypeError, ValueError):
        return False


_MONTHS = "janeiro fevereiro março abril maio junho julho agosto setembro outubro novembro dezembro".split()
_MONTH = "|".join(_MONTHS + [m[:3] for m in _MONTHS])
_DATE = re.compile(
    rf"\b(?:(\d{{4}})-(\d{{2}})-(\d{{2}})|(\d{{1,2}})[/.](\d{{1,2}})(?:[/.](\d{{4}}|\d{{2}}))?"
    rf"|(\d{{1,2}}) (?:de )?({_MONTH})\.?(?: (?:de )?(\d{{4}}))?)\b", re.I
)
_COUNTS = re.compile(r"\b(\d+)\s*(adultos?|crianças?|criancas?|bebês?|bebes?|pessoas?|hóspedes?|hospedes?)\b", re.I)


def _party_matches(text, people):
    words = {"um": 1, "uma": 1, "dois": 2, "duas": 2, "três": 3, "tres": 3, "quatro": 4,
             "cinco": 5, "seis": 6, "sete": 7, "oito": 8, "nove": 9, "dez": 10}
    text = re.sub(r"\b(" + "|".join(words) + r")\b", lambda match: str(words[match[1]]), text.casefold())
    totals, groups = [], {}
    for count, category in _COUNTS.findall(text):
        if category.startswith(("pessoa", "h")):
            totals.append(int(count))
        else:
            key = category[0]  # adulto, criança, bebê
            if key in groups:
                return False
            groups[key] = int(count)
    if any(n != people for n in totals):
        return False
    if groups and sum(groups.values()) != people:
        return False
    # Ages are not counts. Never infer an unnumbered child from the ages.
    rest = _COUNTS.sub("", text)
    return not re.search(r"\b(?:adultos?|crianças?|criancas?|bebês?|bebes?)\b", rest, re.I)


def _requested_dates(text):
    text = " ".join(text.casefold().split())
    text = re.sub(r"\b(\d{1,2})-(\d{1,2})-(\d{4})\b", r"\1/\2/\3", text)
    spans = list(_DATE.finditer(text))
    expected = []
    for match in spans:
        iso_y, iso_m, iso_d, day, month, year, d, m, y = match.groups()
        if m:
            month = next(i for i, name in enumerate(_MONTHS, 1) if name.startswith(m))
        year = iso_y or year or y
        if year and len(year) == 2:
            year = "20" + year
        expected.append((int(year) if year else None, int(iso_m or month), int(iso_d or day or d)))
    if len(expected) == 1:
        left = text[:spans[0].start()]
        short = re.search(r"\b(\d{1,2})\s*(?:a|até|[-–])\s*$", left)
        if short:
            expected.insert(0, (*expected[0][:2], int(short[1])))
    return expected


def expired_quote(message):
    """Stop only fully dated new quotes, never post-sale or mixed requests."""
    if not re.search(r"\b(?:cotaç[aã]o|cotacao|disponibilidade|disponível)\b", message, re.I):
        return False
    cleaned = re.sub(r"\bsem atendimento humano\b", "", message, flags=re.I)
    if re.search(r"\b(?:paguei|pago|pagamento|estorno|reembolso|voucher|nota fiscal|recibo|"
                 r"atendente|humano|equipe|minha reserva|cancel\w*|remarc\w*|alter\w*|hospedei|"
                 r"antes|agora para|ou|mas)\b", cleaned, re.I):
        return False
    requested = _requested_dates(message)
    if len(requested) != 2 or not all(row[0] for row in requested):
        return False
    try:
        start, end = (date(*row) for row in requested)
    except ValueError:
        return False
    return start < end and start < datetime.now(ZoneInfo("America/Sao_Paulo")).date()


def _period_matches(text, start, end):
    expected = _requested_dates(text)
    if not expected:
        if re.search(r"\b(?:amanhã|amanha|hoje|feriado|fim de semana|próxim[oa])\b", text):
            return False
        return not re.search(r"\b\d{1,2}\s*(?:a|até|[-–])\s*\d{1,2}\b", text)
    if len(expected) != 2:
        return False
    if not all(d[0] for d in expected) and (date.fromisoformat(end) - date.fromisoformat(start)).days > 365:
        return False
    for (year, month, day), value in zip(expected, (start, end)):
        actual = date.fromisoformat(value)
        if (month, day) != (actual.month, actual.day) or (year is not None and year != actual.year):
            return False
    return True


def _building_matches(message, building, name, number):
    # Accept a shortened catalog name only when the listing independently
    # uses that exact prefix and identifies this unit. Never guess by number.
    text = " ".join(message.casefold().split())
    canonical = " ".join(building.casefold().split())
    if re.search(r"(?<!\w)" + re.escape(canonical) + r"(?!\w)", text):
        return True
    base = re.fullmatch(r"(.+?) \([^)]+\)", canonical)
    if not base or len(base[1].split()) < 2:
        return False
    prefix = re.escape(base[1])
    return bool(re.fullmatch(prefix + r" +[-–] +(?:apto\.?|apartamento|unidade) +" + number,
                             " ".join(name.casefold().split()))
                and re.search(r"(?<!\w)" + prefix + r"(?=$|[.,!?]|\s+(?:de|do|para|no|entre|em|dia|a partir|com|\d)\b)", text))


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
    if not _party_matches(message, people):
        return "Pode confirmar o total de hóspedes, incluindo adultos e crianças?"
    if not _period_matches(message, start, end):
        return "Pode confirmar as datas de entrada e saída, incluindo o ano?"
    matches = []
    for item in data["opcoes"]:
        if not isinstance(item, dict):
            continue
        name, building = item.get("nome"), item.get("condominio")
        if not isinstance(name, str) or not isinstance(building, str) or not building.strip():
            continue
        if not _building_matches(message, building, name, unit[1]) or not re.search(r"\b" + unit[1] + r"\b", name):
            continue
        matches.append(item)
    if len(matches) != 1:
        return "Não consegui identificar essa unidade com segurança nas opções retornadas. Pode confirmar o condomínio e o número?"
    item = matches[0]
    building = item["condominio"]
    code = item.get("id")
    url = f"https://centraldereservascaldas.com/apartamento/{code}?from={start}&to={end}&persons={people}"
    price = item.get("valor_total")
    if (not re.fullmatch(r"[A-Za-z0-9_-]+", str(code or "")) or item.get("link_reserva") != url
            or item.get("moeda") != "BRL"):
        return "Não consegui validar o link dessa unidade. Posso consultar novamente?"
    if (price is None and re.search(r"\b(?:link|site)\b", message, re.I)
            and not re.search(r"\b(?:sem|n[aã]o)\b[^.!?]{0,45}\b(?:link|site)\b", message, re.I)):
        return (f"Você pode conferir o apartamento {unit[1]} do {building} no site. "
                f"O valor e a disponibilidade para esse período ainda precisam ser confirmados.\n{url}")
    if type(price) not in (int, float) or not 0 < price < float("inf"):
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
    if not ctx.user_content or not ctx.user_content.parts:
        return None
    message = " ".join(p.text for p in ctx.user_content.parts if p.text).strip()
    # A complete affirmative reply only. Never treat a question, correction
    # or a request for a different booking as authorization to share the URL.
    confirm = all(p.text for p in ctx.user_content.parts or []) and re.fullmatch(
        r"(?:sim|exato|confirmo|isso(?: mesmo)?|(?:sim[,!]? )?[ée] essa(?: mesm[oa])?|"
        r"(?:sim[,!]? )?essa mesma)(?:[,!.]? (?:pode )?(?:me )?(?:mandar|enviar) "
        r"(?:o )?link(?:,? por favor)?)?[.!]*",
        " ".join(message.split()), re.I,
    )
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
            if (not confirm or event.author == "human_agent" or getattr(event, "partial", False)
                    or not 0 <= time.time() - event.timestamp <= 600):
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
