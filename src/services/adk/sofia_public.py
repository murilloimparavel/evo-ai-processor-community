"""Keep internal handoff commentary out of CRCN replies and ADK history."""
import logging
import re
import unicodedata

logger = logging.getLogger(__name__)

PUBLIC_RULE = """
Fale diretamente com o cliente. Nunca narre decisões internas, silêncio, ferramentas
ou retomada pela IA. Histórico de atendimento, nomes, etiquetas de contato e
transferências anteriores não demonstram atendimento humano no turno atual.
Sem confirmação atual, continue o pedido mais recente. Não use exit_loop para
simular silêncio. Para voucher não recebido, consulte a reserva quando houver
código válido no contexto. Se faltar, peça só o código, nunca senha ou PIN.
Respeite pedidos explícitos de atendente e transferências confirmadas neste turno.
"""

_INTERNAL = re.compile(
    r"\b(?:nao (?:vou|devo|irei|posso) (?:mais )?intervir|"
    r"(?:nao (?:vou|devo|irei|posso) |sem )(?:responder|enviar (?:novas? )?mensagens?) "
    r"(?:ao?|para (?:o|a)) (?:hospede|cliente)|"
    r"conversa (?:retorne|volte|retornar|voltar) para a ia|"
    r"atendimento humano (?:ja )?esta em (?:curso|andamento) nesta conversa|"
    r"exit_loop|system-data|crcn_humano_atendendo)\b"
)


def public_reply(message, reply):
    normalized = unicodedata.normalize("NFKD", reply.casefold()).encode("ascii", "ignore").decode()
    if not _INTERNAL.search(" ".join(normalized.split())):
        return reply
    logger.warning("sofia.internal_handoff_comment_blocked")
    if re.search(r"\bvoucher\b", message, re.I):
        return ("Sinto muito que o voucher ainda não tenha chegado. "
                "Pode me informar o código de confirmação da reserva para eu verificar? "
                "Não precisa enviar senha nem PIN.")
    return "Desculpe, preciso de mais um detalhe para continuar. Pode me explicar o que precisa?"


def guard_public_reply(callback_context, llm_response):
    content = llm_response.content
    if llm_response.partial or not content or not content.parts:
        return None
    if any(p.function_call or p.function_response for p in content.parts):
        return None
    text = "".join(p.text or "" for p in content.parts if not p.thought)
    user = callback_context.user_content
    message = " ".join(p.text or "" for p in (user.parts or [])) if user else ""
    safe = public_reply(message, text)
    if text == safe:
        return None
    from google.genai.types import Part
    return llm_response.model_copy(update={
        "content": content.model_copy(update={"parts": [Part(text=safe)]})
    })
