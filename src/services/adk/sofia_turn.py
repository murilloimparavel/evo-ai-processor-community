"""Scope Sofia's queue capability to this turn, never to remembered chat text."""
from uuid import UUID


def crm_conversation(metadata, external_id, user_id):
    crm = metadata.get("evoai_crm_data") if isinstance(metadata, dict) else None
    if not isinstance(crm, dict):
        return None
    conversation, contact = crm.get("conversation"), crm.get("contact")
    if not isinstance(conversation, dict) or not isinstance(contact, dict):
        return None
    try:
        conversation_id = UUID(str(conversation.get("id")))
        if conversation_id != UUID(str(external_id)) or UUID(str(contact.get("id"))) != UUID(str(user_id)):
            return None
        if "conversation_id" in crm and UUID(str(crm["conversation_id"])) != conversation_id:
            return None
    except ValueError:
        return None
    return str(conversation_id)


def scope_queue(root, metadata, external_id, user_id):
    """ADK constructs a fresh tree per request. Never use old session IDs here."""
    from .tools.evo_crm.transfer_to_human import create_transfer_to_human_tool

    bound = crm_conversation(metadata, external_id, user_id)
    stack, seen = [root], set()
    holder_factory = None
    while stack:
        agent = stack.pop()
        if id(agent) in seen:
            continue
        seen.add(id(agent))
        stack.extend(getattr(agent, "sub_agents", None) or [])
        tools = getattr(agent, "tools", None) or []
        if bound and getattr(agent, "name", "") == "subagent_posvenda_crcn":
            for tool in tools:
                factory = getattr(getattr(tool, "func", None), "_holder_factory", None)
                if factory and getattr(tool, "name", "") == "consultar_reserva_crcn":
                    holder_factory = factory
                    break
        keep = [t for t in tools if getattr(t, "name", None) != "transfer_to_human"]
        if len(keep) == len(tools):
            continue
        if bound:
            keep.append(create_transfer_to_human_tool(queue_only=True, bound_conversation=bound, bound_contact=str(user_id)))
        agent.tools = keep
    if holder_factory:
        from .sofia_holder import TOOL
        phone = metadata["evoai_crm_data"]["contact"].get("phone_number")
        for agent in (root, *getattr(root, "sub_agents", [])):
            if getattr(agent, "name", "") in {"sofia_orquestradora_crcn", "subagent_posvenda_crcn"}:
                agent.tools = [t for t in agent.tools if getattr(t, "name", "") != TOOL] + [holder_factory(phone)]
    return bound
