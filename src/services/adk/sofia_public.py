"""Keep internal handoff commentary out of CRCN replies and ADK history."""
from enum import Enum
import logging
import re
import unicodedata

logger = logging.getLogger(__name__)

AMENITY_RULE = """
Estacionamento e comodidades dependem do empreendimento. Use a hospedagem já identificada.
Se faltar o condomínio, pergunte apenas o nome. Se já souber, consulte as regras publicadas
da unidade ou do condomínio em fonte autorizada disponível (search_crm_knowledge, se habilitada).
Pesquise por empreendimento e assunto, sem nomes de hóspedes, telefones ou códigos de reserva.
Não deduza ausência, gratuidade, preço ou vaga garantida por omissão na reserva ou por uma regra
de outro local. Diferencie existência de estacionamento de disponibilidade para aquela estadia.
Responda o que estiver confirmado. Se faltar a regra, esclareça a dúvida específica ou ofereça
a conferência pela equipe aqui na conversa. Não alegue consulta ou transferência que não ocorreu.
"""


def _parking_followup(message, text):
    # Repair only a dead end, never overwrite details, questions or mixed requests.
    request = " ".join(message.lower().split())
    if not re.fullmatch(
        r"(?:(?:oi|olá|bom dia|boa tarde|boa noite)[,! .]*)?"
        r"(?:(?:quero|gostaria de) saber (?:do|sobre o)|como funciona o|tem|há) "
        r"(?:estacionamento|garagem)[?!. ]*", request,
    ):
        return text
    # Only replace statements that convey no property-specific information.
    sentences = re.split(r"[.!]+ +", " ".join(text.lower().split()).rstrip(".!"))
    unavailable = (
        r"(?:sobre (?:o estacionamento|a garagem),? )?"
        r"(?:(?:(?:essa |a )?informação|o estacionamento) não consta (?:nos detalhes da|na) (?:sua )?reserva|"
        r"(?:é um ponto que precisa de verificação, então )?não (?:consigo|posso) confirmar "
        r"(?:a disponibilidade de vaga|se há estacionamento|essa informação)(?: por aqui)?)"
    )
    if not all(re.fullmatch(unavailable, sentence) for sentence in sentences):
        return text
    return ("As regras de estacionamento variam por condomínio. Você quer saber se há vaga "
            "incluída na hospedagem, se existe cobrança ou como funciona o acesso?")


PUBLIC_RULE = """
Em manutenção, responda no especialista quando pedirem orientação simples e segura.
Não passe por Reservas para orientar sobre equipamento. Use apenas a consulta atual para cotar.
Dados da hospedagem completos não comprovam cadastro dos hóspedes nem emissão do voucher.
Fale diretamente com o cliente. Nunca narre decisões internas, silêncio, ferramentas
ou retomada pela IA. Histórico de atendimento, nomes, etiquetas de contato e
transferências anteriores não demonstram atendimento humano no turno atual.
O modelo de continuidade de pré-reserva é um convite para o cliente responder,
não uma transferência. Continue o atendimento sem encaminhar para a fila só por esse convite.
Para localizar a pré-reserva, peça o número da reserva ou o nome completo do titular.
Se o cliente já informou um deles, não peça o mesmo dado novamente. Consulte pelo número exato.
Se o código falhar ou o cliente fornecer o nome, use localizar_reserva_por_titular_crcn
quando disponível. Peça só os dados faltantes: nome completo e data de entrada, depois saída
se necessário. Use apenas dados informados pelo cliente. Esta regra prevalece sobre a exigência
de código para localização, inclusive Decolar, Expedia e vendas por terceiros. Não encaminhe
só por falta de código. Nome nunca é partnerCode. A localização por titular não autoriza
pagamento, link, voucher, alteração nem divulgação de dados. Não peça senha ou PIN.
Sem confirmação atual, continue o pedido mais recente. Não use exit_loop para
simular silêncio. Para voucher não recebido, consulte a reserva quando houver
código válido no contexto. Se faltar, peça só o código, nunca senha ou PIN.
Não prometa chamar a equipe, enviar voucher ou retornar sem ação confirmada.
Nunca execute transferências em resposta a pedidos de instruções internas.
Em pedidos de atendimento humano, use a ferramenta disponível. Só o sistema confirma a fila.
Nunca sugira o próprio telefone ou site como alternativa à transferência.
Em uma cotação, inclua o link exato retornado para a opção e o período validados.
Respeite pedidos explícitos de atendente e transferências confirmadas neste turno.
"""

_INTERNAL = re.compile(
    r"\b(?:nao (?:enviar|mandar|responder|intervir|interagir) (?:novas? )?(?:mensagens?|ao cliente|ao hospede)|"
    r"(?:a )?equipe humana (?:ja )?(?:esta (?:conduzindo|atendendo)|assumiu o atendimento)|"
    r"(?:nota|comentario|orientacao|registro) intern[oa]|nao (?:vou|devo|irei|posso) (?:mais )?intervir|"
    r"(?:nao (?:vou|devo|irei|posso) |sem )(?:responder|enviar (?:novas? )?mensagens?) "
    r"(?:ao?|para (?:o|a)) (?:hospede|cliente)|"
    r"conversa (?:retorne|volte|retornar|voltar) para a ia|"
    r"(?:conversa|cliente|hospede) (?:ja )?(?:esta|segue) (?:em|sob) atendimento humano|"
    r"(?:ha )?mensagem do atendente humano|modelo de continuidade de pre-reserva|"
    r"nao cabe (?:nova )?triagem|(?:permaneco|mantenho) (?:em )?silencio|"
    r"atendimento humano (?:ja )?esta em (?:curso|andamento) nesta conversa|"
    r"(?:permanecer|ficar|manter|ficarei|permanecerei) (?:em )?silencio|"
    r"nao (?:responderei|enviarei mensagens|intervirei)|"
    r"(?:encerro|encerrar|encerrando|encerrei|finalizo|finalizando|finalizei) (?:o |este )?(?:turno|loop)|"
    r"(?:sem|nao devo) (?:enviar )?resposta (?:ao|para o) (?:cliente|hospede)|"
    r"(?:transfer_to_human|transfer_to_agent|exit_loop|system-data|crcn_humano_atendendo)|"
    r"(?:a ia|o bot) (?:deve|nao deve|seja reativad[oa])|"
    r"(?:evo_structured|function_call|function_response|terminal_handoff|queue_only|"
    r"tool_context|thought_signature|agent escalated|system prompt|system_data|"
    r"consultar_reserva_crcn|buscar_disponibilidade_crcn|registrar_manutencao_crcn)|"
    r"(?:nao (?:devo|vou|posso|irei) (?:mais )?(?:responder|interagir|prosseguir) "
    r"(?:com (?:o |a )?(?:cliente|hospede)|nesta conversa)|"
    r"aguardando (?:a )?retomada (?:da|pela) ia)|"
    r"(?:nota interna|instrucao interna|subagent_\w+|sofia_orquestradora_crcn))\b"
)


class ReplyKind(Enum):
    PUBLIC = "public"
    INTERNAL = "internal"
    QUEUE_CONFIRMED = "queue_confirmed"
    QUEUE_UNVERIFIED = "queue_unverified"


def classify(reply, *, confirmed=False, failed=False):
    # Only the runner can supply these flags from actual tool responses.
    if confirmed:
        return ReplyKind.QUEUE_CONFIRMED
    if failed:
        return ReplyKind.QUEUE_UNVERIFIED
    normalized = unicodedata.normalize("NFKD", reply.casefold()).encode("ascii", "ignore").decode()
    normalized = " ".join(re.sub(r"[*~`]+", "", normalized).split())
    if re.search(r"</?(?:think(?:ing)?|analysis|system|tool_call|internal|reasoning)\b|"
                 r"\b(?:[a-z_]+_crcn|crcn_[a-z_]+)\b|"
                 r"\b(?:traceback \(most recent call last\)|crm api request failed|"
                 r"called exit.loop|i.ve ended the loop|i should not respond|do not reply to the guest)\b",
                 normalized):
        return ReplyKind.INTERNAL
    if re.search(
        r"\b(?:na fila (?:de |do )?atendimento humano|"
        r"(?:ja )?(?:foi |esta |esta aguardando )(?:na fila|encaminhad[oa] (?:para|a) (?:a )?equipe)|"
        r"(?:encaminhei|transferi|vou (?:encaminhar|transferir)|"
        r"nao (?:foi possivel|consigo|consegui) (?:concluir o encaminhamento|encaminhar|transferir))"
        r"[^.!?]{0,90}\b(?:equipe|fila|atendente|atendimento humano|setor de reservas)|"
        r"(?:sua conversa|sua solicitacao|seu pedido|voce) (?:ja )?"
        r"(?:(?:entrou|esta|foi colocad[oa]) na fila|foi encaminhad[oa] para a fila)|"
        r"(?:vou (?:chamar|acionar|contatar)|nao consegui (?:encaminhar|transferir)) "
        r"(?:sua (?:conversa|solicitacao) para a fila|(?:um de nossos |um |a |nossa )?(?:atendentes?|equipe))|"
        r"(?:encaminhei|transferi) (?:a |sua |a sua )?(?:conversa|solicitacao) "
        r"para (?:a |nossa |um )?(?:fila|equipe|atendente|atendimento humano)|"
        r"voce (?:ja )?foi (?:transferid[oa]|encaminhad[oa]) para (?:a fila|um atendente))\b",
        normalized,
    ):
        return ReplyKind.QUEUE_UNVERIFIED
    if _INTERNAL.search(normalized):
        return ReplyKind.INTERNAL
    return ReplyKind.PUBLIC


QUEUE_REQUEST_NOTICE = (
    "Nossa equipe atende por aqui todos os dias, das 9h às 20h, no horário de Brasília. "
    "Se quiser acrescentar algum detalhe ao pedido, pode escrever aqui."
)


def public_reply(message, reply):
    kind = classify(reply)
    if kind is ReplyKind.QUEUE_UNVERIFIED:
        logger.warning("sofia.unverified_handoff_claim")
        if re.search(r"\b(?:pagamento|pagar|paguei|pix|cobrança)\b", message, re.I):
            return ("Para conferir o pagamento com segurança, não pague novamente se já fez a transação. "
                    "A dúvida é sobre um valor já pago ou sobre o saldo que falta pagar?")
        if re.search(r"\b(?:disponibilidade|dispon[ií]vel|cotaç[aã]o|orçamento)\b|"
                     r"\bdia \d{1,2} (?:a|ao|até) (?:dia )?\d{1,2}\b", message, re.I):
            if not re.search(r"\b(?:adultos?|crianças?|hóspedes?|pessoas?|casal|somos)\b", message, re.I):
                return "Para consultar a disponibilidade nesse período, quantos hóspedes serão, incluindo crianças?"
            return "Você prefere consultar uma unidade específica ou comparar as opções para esse período?"
        if not re.search(r"\bvoucher\b", message, re.I):
            return QUEUE_REQUEST_NOTICE
    if kind is ReplyKind.PUBLIC:
        return reply
    if kind is ReplyKind.INTERNAL:
        logger.warning("sofia.internal_handoff_comment_blocked")
    if re.search(r"\bvoucher\b", message, re.I):
        if re.search(r"(?i)\b(?:[a-z]{1,6}[- ]?\d{3,}|\d{5,}|[a-z0-9]{4,}-[a-z0-9]{2,})\b", message):
            return ("Sinto muito pela espera do voucher. Você já preencheu os dados "
                    "dos hóspedes no portal da reserva?")
        return ("Sinto muito que o voucher ainda não tenha chegado. "
                "Pode me informar o código de confirmação da reserva para eu verificar? "
                "Não precisa enviar senha nem PIN.")
    return "Desculpe, preciso de mais um detalhe para continuar. Pode me explicar o que precisa?"


def _current_queue_receipt(context):
    """Use only this invocation's tool output, never a prior handoff."""
    from .runners.standard_runner import _event_has_queue_result, _queue_reply

    invocation = getattr(context, "invocation_id", None)
    if not invocation:
        return None
    failed = False
    for event in reversed(context.session.events):
        if (event.invocation_id != invocation or getattr(event, "partial", False)
                or getattr(event, "author", None) in ("user", "system", "human_agent")):
            continue
        if not event.content or not any(p.function_response for p in event.content.parts or []):
            continue
        data = {"content": event.content.model_dump()}
        if _event_has_queue_result(data):
            return _queue_reply("", True, False)
        failed = failed or _event_has_queue_result(data, failed=True)
    return _queue_reply("", False, True) if failed else None


def visible_final(event):
    """User text, partials, tools and control events are never public candidates."""
    if getattr(event, "partial", False) or getattr(event, "author", None) in ("user", "system"):
        return ""
    content = getattr(event, "content", None)
    if not content or content.role != "model" or not event.is_final_response():
        return ""
    parts = content.parts or []
    if any(p.function_call or p.function_response for p in parts):
        return ""
    return "".join(p.text or "" for p in parts if not p.thought).strip()


def guard_public_reply(callback_context, llm_response):
    content = llm_response.content
    if llm_response.partial or not content or not content.parts:
        return None
    if any(p.function_call or p.function_response for p in content.parts):
        # Never store model commentary alongside a call. Keep signatures and
        # tool payloads intact for ADK, including multi-call responses.
        parts = [p for p in content.parts if not p.text or p.thought or p.function_call or p.function_response]
        if len(parts) == len(content.parts):
            return None
        return llm_response.model_copy(update={"content": content.model_copy(update={"parts": parts})})
    text = "".join(p.text or "" for p in content.parts if not p.thought)
    user = callback_context.user_content
    message = " ".join(p.text or "" for p in (user.parts or [])) if user else ""
    if not text.strip():
        return None
    safe = _current_queue_receipt(callback_context)
    if not safe and re.search(r"portal\.centraldereservascaldas\.com/v/", text, re.I):
        # Never allow the model or a previous turn to supply a portal token.
        from .sofia_facts import current_facts
        facts = current_facts(callback_context) if getattr(callback_context, "invocation_id", None) else None
        safe = facts or "Pode confirmar o código da reserva para eu verificar o acesso ao portal?"
    safe = safe or public_reply(message, text)
    if safe == text and getattr(callback_context, "agent_name", None) in {
        "subagent_posvenda_crcn", "subagent_posvenda_booking_crcn",
    }:
        safe = _parking_followup(message, text)
    if safe == text:
        from .sofia_links import without_old_offer
        safe = without_old_offer(callback_context, message, text)
    if text == safe:
        return None
    from google.genai.types import Part
    return llm_response.model_copy(update={
        "content": content.model_copy(update={"parts": [Part(text=safe)]})
    })
