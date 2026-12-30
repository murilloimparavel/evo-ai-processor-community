"""Commercial replies from Sofia must not renew historical offers."""
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

SOFIA = "sofia_orquestradora_crcn"
QUOTE_RULE = (
    "Uma saudação isolada pede apenas acolhimento e uma pergunta aberta. "
    "Histórico não comprova preço nem disponibilidade. Nunca renove uma oferta "
    "antiga sem consultar novamente. Se a entrada já passou em Brasília, "
    "peça novas datas antes de cotar. Preserve perguntas sobre estadias anteriores."
)
_GREETING = re.compile(r"(?:oi+|ol[aá]|bom dia|boa tarde|boa noite)[!?. ,]*", re.I)
_OFFER = re.compile(r"R\s*\$|segue[m]? válid[ao]s?|continuam? válid[ao]s?|disponíve(?:l|is)|[?&]from=", re.I)
_START = re.compile(r"[?&]from=(\d{4}-\d\d-\d\d)\b", re.I)
_RANGE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{4}))?\s*(?:a|até|ao|-|–)\s*\d{1,2}/\d{1,2}/(\d{4})\b", re.I)


_ENTRY = re.compile(r"\b(?:check[- ]?in|entrada)\s*(?:em|dia|:)?\s*(\d{1,2})/(\d{1,2})/(\d{4})\b", re.I)
_HISTORY = re.compile(r"\b(?:paguei|pago|pagou|reembolso|estorno|recibo|extrato|nota fiscal)\b", re.I)


def _starts(text):
    for day, month, year in _ENTRY.findall(text):
        try:
            yield date(int(year), int(month), int(day))
        except ValueError:
            continue
    for value in _START.findall(text):
        try:
            yield date.fromisoformat(value)
        except ValueError:
            continue
    for day, month, year, end_year in _RANGE.findall(text):
        try:
            yield date(int(year or end_year), int(month), int(day))
        except ValueError:
            continue


def commercial_reply(agent, message, reply, *, plain_text, today=None):
    if agent != SOFIA:
        return reply
    if plain_text and _GREETING.fullmatch((message or "").strip()):
        return "Olá! Como posso te ajudar hoje?"
    if _HISTORY.search(message or "") and not _START.search(reply):
        return reply
    today = today or datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    if _OFFER.search(reply) and any(start < today for start in _starts(reply)):
        return "A data de entrada dessa cotação já passou. Quais datas de entrada e saída você quer consultar agora?"
    return reply


def guard_model_quote(callback_context, llm_response):
    """Filter final text before ADK stores it. Leave tool calls and streaming alone."""
    content = llm_response.content
    if llm_response.partial or not content or not content.parts:
        return None
    if any(not part.text or part.thought for part in content.parts):
        return None
    text = "".join(part.text for part in content.parts)
    if not _OFFER.search(text):
        return None
    user = callback_context.user_content
    parts = (user.parts if user else None) or []
    message = "\n".join(part.text or "" for part in parts)
    safe = commercial_reply(SOFIA, message, text, plain_text=all(part.text for part in parts))
    if safe == text:
        return None
    from google.genai.types import Part
    return llm_response.model_copy(update={
        "content": content.model_copy(update={"parts": [Part(text=safe)]})
    })
