"""Enforce the same tree advertised by ADK, even for invalid provider calls."""
import logging
import re
from uuid import uuid4

logger = logging.getLogger(__name__)


def guard_internal_transfer(tool, args, tool_context):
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
    import unicodedata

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
