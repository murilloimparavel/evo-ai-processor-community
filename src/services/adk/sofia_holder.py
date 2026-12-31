"""Bound read-only reservation lookup for channel resales."""
import json
import re
import unicodedata
from datetime import date
from uuid import uuid4

import httpx
from google.adk.tools import FunctionTool, ToolContext

BASE = "https://search-api.caldasindica.com/api/v1/reservations/"
TOOL = "localizar_reserva_por_titular_crcn"
ASK = "Esse número pode ser da agência que vendeu a hospedagem. Qual é o nome completo do titular e a data de entrada?"
ARRIVAL = "Qual é a data de entrada da reserva? Pode enviar no formato dia/mês/ano."
DEPARTURE = "Pode confirmar também a data de saída, com dia, mês e ano?"
REPLIES = {
    "SOLICITAR_SAIDA": DEPARTURE,
    "TITULAR_LOCALIZADO": "Localizei uma reserva com os dados informados. Como posso ajudar com essa hospedagem?",
    "SEM_CORRESPONDENCIA_UNICA": "Não consegui identificar uma única reserva com esses dados. Pode conferir o nome do titular e as datas no comprovante?",
    "DADOS_INCOMPLETOS": "Pode conferir o nome completo do titular e as datas da hospedagem, incluindo o ano?",
    "STAYS_UNAVAILABLE": "A consulta está temporariamente indisponível. Podemos tentar novamente em instantes.",
}


def normalized(text):
    return " ".join("".join(c for c in unicodedata.normalize("NFD", text.casefold())
                            if not unicodedata.combining(c)).split())


def bind_lookup(headers):
    # Resolve credentials from the already authorized code lookup, never model arguments.
    token = next((v for k, v in headers.items() if k.lower() == "x-reservation-lookup-token"), None)
    if not token or not isinstance(token, str) or "{" in token:
        return None

    def build(phone):
        async def localizar_reserva_por_titular_crcn(
            nome_completo: str, entrada: str, tool_context: ToolContext, saida: str = ""
        ) -> dict:
            """Localiza reserva pelo nome completo e entrada YYYY-MM-DD informados pelo cliente, mesmo em outro canal. Saída YYYY-MM-DD se conhecida."""
            texts = [normalized(" ".join(p.text or "" for p in e.content.parts or []))
                     for e in tool_context.session.events[-40:] if e.author == "user" and e.content]
            name = normalized(nome_completo)
            if len(name.split()) < 2 or not any(re.search(
                    r"(?<!\w)" + re.escape(name) + r"(?!\w)", t) for t in texts):
                return {"codigo": "DADOS_INCOMPLETOS"}
            if not _provided_date(entrada, texts) or (saida and not _provided_date(saida, texts)):
                return {"codigo": "DADOS_INCOMPLETOS"}
            try:
                async with httpx.AsyncClient(timeout=18, follow_redirects=False) as client:
                    response = await client.post(
                        BASE + "by-holder", headers={"x-reservation-lookup-token": token},
                        json={"nome_completo": nome_completo, "entrada": entrada,
                              "saida": saida, "telefone_crm": phone})
                    data = response.json() if response.status_code == 200 else {}
                code = data.get("codigo") if isinstance(data, dict) else None
                if code == "TITULAR_LOCALIZADO" and not (
                        data.get("sucesso") is True and data.get("encontrada") is True
                        and data.get("entrada") == entrada and (data.get("contato_confere") is True
                        or (saida and data.get("saida") == saida))):
                    code = None
                if code in REPLIES:
                    return {"codigo": code}
            except (httpx.HTTPError, ValueError, TypeError):
                pass
            return {"codigo": "STAYS_UNAVAILABLE"}

        return FunctionTool(func=localizar_reserva_por_titular_crcn)
    return build


def lookup_reply(ctx):
    for event in reversed(ctx.session.events):
        if event.invocation_id != ctx.invocation_id:
            break
        if event.author in ("system", "user") or not event.content:
            continue
        for part in event.content.parts or []:
            result = part.function_response
            if not result or not isinstance(result.response, dict):
                continue
            data = result.response
            if result.name == TOOL:
                return REPLIES.get(data.get("codigo"), REPLIES["STAYS_UNAVAILABLE"])
            if result.name == "consultar_reserva_crcn":
                if isinstance(data.get("result"), str):
                    try:
                        data = json.loads(data["result"])
                    except ValueError:
                        return None
                if isinstance(data, dict) and data.get("codigo") == "RESERVATION_NOT_FOUND":
                    return ASK
    return None


def _provided_date(value, texts):
    """Require customer evidence for every lookup, including model-generated calls."""
    try:
        parsed = date.fromisoformat(value)
    except (ValueError, TypeError):
        return False
    if parsed.isoformat() != value:
        return False
    pattern = (rf"(?<!\d)(?:{value}|0?{parsed.day}[./-]0?{parsed.month}"
               rf"(?:[./-]{parsed.year}|(?![./-]\d)))(?!\d)")
    return any(re.search(pattern, text) for text in texts)


def _date(text):
    match = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", text.strip())
    if match:
        day, month, year = map(int, match.groups())
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            pass
    return None


def holder_step(ctx, agent, text):
    """Handle the common name → check-in → check-out exchange without guessing dates."""
    from google.genai import types
    if not any(getattr(t, "name", None) == TOOL for t in agent.tools):
        return None
    history = []
    for e in reversed(ctx.session.events):
        if e.invocation_id == ctx.invocation_id or e.author == "system" or not e.content:
            continue
        if e.author == "human_agent":
            break
        visible = "".join(p.text or "" for p in e.content.parts or [] if not p.thought).strip()
        if visible:
            history.append((e.author, visible))
        if len(history) == 5:
            break
    if not history or history[0][0] == "user":
        return None
    last = history[0][1]
    if last == ASK or last.endswith("o número da reserva ou o nome completo do titular?"):
        if re.search(r"\b(?:atendente|humano|pagamento|voucher|reserva|obrigad[oa]|nao|quero)\b", normalized(text)):
            return None
        if re.fullmatch(r"[A-ZÀ-Ý][^\W\d_]+(?: +(?:d[aeo]s? +)?[A-ZÀ-Ý][^\W\d_]+){1,7}", text.strip()):
            return types.Part(text=ARRIVAL)
    if last not in (ARRIVAL, DEPARTURE):
        return None
    offset = 1 if last == ARRIVAL else 3
    if len(history) <= offset or history[offset][0] != "user":
        return None
    if offset == 3 and (history[1][0] != "user" or history[2][1] != ARRIVAL):
        return None
    start = _date(text if offset == 1 else history[1][1])
    end = _date(text) if offset == 3 else ""
    if not start or end is None:
        return None
    call = types.Part.from_function_call(name=TOOL, args={
        "nome_completo": history[offset][1], "entrada": start, "saida": end})
    call.function_call.id = "call_" + uuid4().hex
    return call
