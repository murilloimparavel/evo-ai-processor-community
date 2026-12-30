"""Enforce the same tree advertised by ADK, even for invalid provider calls."""
import logging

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
