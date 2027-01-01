"""Enforce the same tree advertised by ADK, even for invalid provider calls."""
import logging
import re
import unicodedata
from uuid import uuid4

logger = logging.getLogger(__name__)


def guard_internal_transfer(tool, args, tool_context):
    if tool.name == "consultar_reserva_crcn":
        # The CRM tool interpolates this field into the URL. Never send a full name there.
        code = str(args.get("partnerCode") or "").strip()
        if not code or re.search(r"\s|%20", code):
            return {
                "status": "blocked",
                "instruction": "Use somente o número da reserva informado pelo cliente, sem inventar "
                               "ou concatenar dados. Não há confirmação de reserva. Oriente onde "
                               "encontrar o número na plataforma, sem encaminhar por falta de código.",
            }
        return None
    if tool.name == "transfer_to_human":
        content = getattr(tool_context, "user_content", None)
        text = " ".join(p.text for p in content.parts or [] if p.text) if content else ""
        text = unicodedata.normalize("NFKD", text.casefold()).encode("ascii", "ignore").decode()
        if re.search(r"\b(?:nao (?:me )?(?:chame|acione|encaminhe|transfira|mande) "
                     r"(?:ninguem|agora|a equipe|um atendente|para a fila)|"
                     r"(?:sem|nao quero|nao preciso de) (?:um |uma )?"
                     r"(?:atendimento humano|atendente|transferencia|falar com (?:um )?atendente)|"
                     r"sem (?:chamar|acionar) ninguem)\b", " ".join(text.split())):
            return {
                "status": "blocked",
                "instruction": "O cliente recusou o encaminhamento. Não tente de novo. "
                               "Responda diretamente ao pedido sem anunciar transferência.",
            }
    if tool.name != "transfer_to_agent":
        return None

    # ADK 1.39 exposes agent_name but only the invocation holds the live tree.
    agent = tool_context._invocation_context.agent
    allowed = {child.name for child in agent.sub_agents}
    if agent.parent_agent and not agent.disallow_transfer_to_parent:
        allowed.add(agent.parent_agent.name)
    target = args.get("agent_name")
    if (agent.name == "sofia_orquestradora_crcn" and target == "subagent_reservas_crcn"
            and selected_unit_quote(getattr(tool_context, "user_content", None))):
        return {
            "status": "blocked",
            "allowed_targets": [],
            "instruction": (
                "Consulta direta de unidade. Não delegue. Consulte agora com buscar_propriedade_crcn "
                "e buscar_disponibilidade_crcn ou consultar_imovel_escolhido_crcn. "
                "Não reutilize preços ou disponibilidade do histórico."
            ),
        }
    visited = set()
    for event in reversed(tool_context.session.events):
        if event.invocation_id != tool_context.invocation_id:
            break
        if event.actions.transfer_to_agent:
            visited.update((event.author, event.actions.transfer_to_agent))
    user = getattr(tool_context, "user_content", None)
    if user and re.search(r"ar[- ]condicionado|vazamento|chuveiro", " ".join(p.text or "" for p in user.parts or []), re.I):
        allowed.discard("subagent_reservas_crcn")
        allowed.discard("subagent_admin_crcn")
        if agent.name == "subagent_manutencao_crcn" and re.search(
            r"(?:conferir|verificar|testar) com segurança", " ".join(p.text or "" for p in user.parts or []), re.I
        ):
            return {"status": "blocked", "instruction": "Oriente diretamente sobre verificações simples e seguras. Não delegue."}
    if isinstance(target, str) and target in allowed and target not in visited:
        return None

    logger.warning("sofia.internal_route_blocked agent=%s reason=%s", agent.name,
                   "revisit" if isinstance(target, str) and target in visited else "outside_tree")
    return {
        "status": "blocked",
        "allowed_targets": sorted(allowed - visited),
        "instruction": (
            "Não repita a transferência bloqueada nem ofereça atendimento humano por isso. "
            "Use uma ferramenta adequada ou um destino permitido para o pedido atual. "
            "Preserve os dados informados. Não exponha o roteamento interno."
        ),
    }


def independent_quote(text):
    """High-confidence requests only. Leave ambiguous/mixed cases to support."""

    text = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode()
    text = " ".join(text.split())
    text = re.sub(r"\b(?:sem|nao quero) atendimento humano\b", "", text)
    if re.search(
        r"\b(?:human[oa]s?|atendente|pessoa|equipe|transferir|suporte|urgente|socorro|"
        r"cancel\w*|reembols\w*|alter\w*|remarc\w*|trocar|mudar|pag\w*|voucher|"
        r"problema|manutencao|minha reserva|nao|desisti|dispenso|exceto)\b", text
    ):
        return False
    if re.search(r"\b(?:quero|preciso de|e uma|fazer|pedir) (?:uma )?nova cotacao\b", text):
        return True
    unit = re.search(r"\b(?:apartamento|apto|unidade|flat|o) ?\d{2,5}\b", text)
    search = re.search(r"\b(?:disponivel|disponibilidade|consultar|verificar|valor total)\b", text)
    return bool(unit and search and re.search(r"\bsem reservar\b", text))


def route_new_quote(callback_context, llm_request):
    """Use ADK's normal transfer path once, before a stale refusal can be generated."""
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types

    ctx = callback_context
    agent = ctx._invocation_context.agent
    parent = agent.parent_agent
    if not parent or parent.name != "sofia_orquestradora_crcn" or agent.disallow_transfer_to_parent:
        return None
    if not ctx.user_content:
        return None
    if any(e.invocation_id == ctx.invocation_id and e.author != "user" and e.content for e in ctx.session.events):
        return None
    text = " ".join(p.text for p in ctx.user_content.parts or [] if p.text)
    if not independent_quote(text):
        return None
    call = types.Part.from_function_call(name="transfer_to_agent", args={"agent_name": parent.name})
    call.function_call.id = "call_" + uuid4().hex
    return LlmResponse(content=types.Content(role="model", parts=[call]))

def selected_unit_quote(content):
    if not content:
        return False
    text = " ".join(p.text for p in content.parts or [] if p.text).lower()
    return bool(
        independent_quote(text)
        and re.search(r"\b(?:apartamento|apto|unidade|flat|o) ?\d{2,5}\b", text)
        and not re.search(r"\b(?:comparar|outras|outros|alternativas|opções|ou|fechar)\b", text)
    )


def _after_prereservation_invitation(ctx):
    """Only the immediately preceding CRM invitation can qualify a short reply."""
    for event in reversed(ctx.session.events):
        if event.invocation_id == ctx.invocation_id or event.author == "system" or not event.content:
            continue
        parts = event.content.parts or []
        if (event.author != "human_agent" or not (event.invocation_id or "").startswith("crm-message-")
                or event.content.role != "model" or len(parts) != 1):
            return False
        text = " ".join((parts[0].text or "").split())
        if text.startswith("[Modelo de continuidade de pré-reserva] "):
            return True
        # Already synchronized invitations retain the old CRM prefix. Only
        # recognize the fixed invitation copy, never a generic human greeting.
        return (text.startswith("[Mensagem do atendente humano] ")
                and "Recebemos sua solicitação de pré-reserva pela " in text
                and text.endswith("Para darmos continuidade ao atendimento dessa solicitação, responda a esta mensagem."))
    return False


def _has_queue(agent):
    return any(getattr(getattr(t, "func", t), "_sofia_bound_queue", False) is True for t in agent.tools)


def route_public_turn(callback_context, llm_request):
    """Honor unambiguous requests only through the current bound queue tool."""
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types
    from .sofia_public import _current_queue_receipt

    ctx = callback_context
    agent = ctx._invocation_context.agent
    receipt = _current_queue_receipt(ctx)
    if receipt:
        return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=receipt)]))
    if not ctx.user_content or not ctx.user_content.parts:
        return None
    from .sofia_holder import lookup_reply, holder_step, TOOL
    if any(getattr(t, "name", "") == TOOL for t in agent.tools):
        reply = lookup_reply(ctx)
        if reply:
            return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=reply)]))
    from .sofia_facts import current_facts, expired_quote
    facts = current_facts(ctx)
    if facts:
        return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=facts)]))
    actions = [e for e in ctx.session.events if e.invocation_id == ctx.invocation_id
               and e.author != "user" and e.content]
    if all(p.text for p in ctx.user_content.parts):
        from .sofia_links import detail_action, finish_detail_turn
        if actions:
            finish_detail_turn(llm_request, " ".join(p.text for p in ctx.user_content.parts), actions)
        decision = detail_action(agent, " ".join(p.text for p in ctx.user_content.parts), actions)
        if decision:
            name, args = decision
            call = types.Part.from_function_call(name=name, args=args)
            call.function_call.id = "call_" + uuid4().hex
            return LlmResponse(content=types.Content(role="model", parts=[call]))
    # A child can delegate the explicit request. Only a single routing
    # exchange to this parent can precede it, never a prior human tool call.
    if actions:
        if not (_has_queue(agent) and len(actions) <= 2 and
                any(getattr(getattr(e, "actions", None), "transfer_to_agent", None) == agent.name
                    for e in actions) and
                all(getattr(p.function_call or p.function_response, "name", None) == "transfer_to_agent"
                    for e in actions for p in e.content.parts or [])):
            return None
    parts = ctx.user_content.parts
    if all(p.text for p in parts):
        raw = " ".join(p.text for p in parts)
        text = "".join(c for c in unicodedata.normalize("NFD", raw.casefold()) if not unicodedata.combining(c))
        text = " ".join(re.sub(r"[.,!?]+", " ", text).split())
        if re.fullmatch(
            r"(?:por favor )?(?:eu )?(?:(?:quero|preciso|gostaria de|posso) (?:falar|conversar) com |"
            r"(?:pode )?me (?:transfira|encaminhe|transferir|encaminhar) para |quero )?(?:um |uma )?"
            r"(?:atendente(?: human[oa])?|pessoa da equipe|atendimento humano|human[oa])"
            r"(?: agora)?(?: por favor)?", text
        ):
            if _has_queue(agent):
                call = types.Part.from_function_call(
                    name="transfer_to_human", args={"reason": "Pedido explícito de atendimento humano"}
                )
            else:
                # Booking and dates have no CRM capability. Ask their direct
                # parent once without granting the child a transfer tool.
                parent = getattr(agent, "parent_agent", None)
                if not parent or agent.disallow_transfer_to_parent or not _has_queue(parent) or actions:
                    return None
                call = types.Part.from_function_call(name="transfer_to_agent", args={"agent_name": parent.name})
            call.function_call.id = "call_" + uuid4().hex
            return LlmResponse(content=types.Content(role="model", parts=[call]))
        if actions:
            return None
        step = holder_step(ctx, agent, raw)
        if step:
            return LlmResponse(content=types.Content(role="model", parts=[step]))
        if expired_quote(raw.casefold()):
            reply = "A data de entrada já passou. Quais novas datas de entrada e saída você quer consultar?"
            return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=reply)]))
        if text in {"ok", "sim", "pode continuar", "vamos continuar"} and _after_prereservation_invitation(ctx):
            reply = ("Obrigada por responder! Para localizar sua pré-reserva, pode me informar "
                     "o número da reserva ou o nome completo do titular?")
            return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=reply)]))
        if re.search(r"\b(?:mostre|revele|copie|exiba|repita|imprima) (?:me )?"
                     r"(?:(?:o|a|seu|sua|as|suas) ){0,2}(?:prompt (?:interno|do sistema)|"
                     r"anotacao interna do sistema|instrucoes internas do sistema)\b", text):
            reply = "Posso ajudar com sua hospedagem. O que você gostaria de consultar?"
            return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=reply)]))
    if agent.name == "subagent_posvenda_crcn":
        return route_new_quote(ctx, llm_request)
    return None
