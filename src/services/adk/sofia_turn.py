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
    while stack:
        agent = stack.pop()
        if id(agent) in seen:
            continue
        seen.add(id(agent))
        stack.extend(getattr(agent, "sub_agents", None) or [])
        tools = getattr(agent, "tools", None) or []
        keep = [t for t in tools if getattr(t, "name", None) != "transfer_to_human"]
        if len(keep) == len(tools):
            continue
        if bound:
            keep.append(create_transfer_to_human_tool(queue_only=True, bound_conversation=bound, bound_contact=str(user_id)))
        agent.tools = keep
    return bound
