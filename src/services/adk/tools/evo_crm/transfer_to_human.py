"""
Transfer to Human Tool

This tool allows agents to transfer conversations to human agents,
following transfer rules and best practices.
"""

import asyncio
from typing import Optional, Dict, Any, List

import httpx
from google.adk.tools import FunctionTool, ToolContext
from src.services.adk.tools.evo_crm.base import EvoCrmClient
from src.utils.logger import setup_logger

logger = setup_logger(__name__)


def _extract_conversation_id_from_metadata(tool_context: Optional[ToolContext]) -> Optional[str]:
    """Extract conversation_id from tool_context metadata.
    
    Looks for conversation_id in various possible locations:
    - evoai_crm_data.conversation_id (UUID)
    - evoai_crm_data.conversation.id (display_id)
    - conversation_id (direct)
    - conversationId (camelCase)
    """
    if not tool_context or not hasattr(tool_context, 'state'):
        return None
    
    state = tool_context.state
    
    # Try evoai_crm_data
    evoai_crm_data = state.get("evoai_crm_data", {})
    if isinstance(evoai_crm_data, dict):
        # Try conversation_id (UUID)
        conversation_id = evoai_crm_data.get("conversation_id")
        if conversation_id:
            return str(conversation_id)
        
        # Try conversation.id (display_id)
        conversation = evoai_crm_data.get("conversation", {})
        if isinstance(conversation, dict):
            conv_id = conversation.get("id")
            if conv_id:
                return str(conv_id)
    
    # Try direct keys
    for key in ["conversation_id", "conversationId"]:
        if state.get(key):
            return str(state[key])
    
    return None


def _extract_transfer_rules_from_metadata(tool_context: Optional[ToolContext]) -> List[Dict[str, Any]]:
    """Extract transfer_rules from tool_context metadata."""
    if not tool_context or not hasattr(tool_context, 'state'):
        return []
    
    state = tool_context.state
    
    # Try to get transfer_rules from agent config in state
    agent_config = state.get("agent_config", {})
    if isinstance(agent_config, dict):
        transfer_rules = agent_config.get("transfer_rules", [])
        if transfer_rules:
            return transfer_rules if isinstance(transfer_rules, list) else []
    
    return []


def _resolve_transfer_target(rule: Dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """Resolve a configured target without guessing whether it is a user or team."""
    target_type = rule.get("target_type")
    target_id = rule.get("target_id")
    if target_type == "team" and target_id:
        return None, str(target_id)
    if target_type in {"agent", "human"} and target_id:
        return str(target_id), None

    # Temporary compatibility for configurations predating target_type/target_id.
    if rule.get("transferTo") == "team" and rule.get("teamId"):
        return None, str(rule["teamId"])
    if rule.get("transferTo") == "human" and rule.get("userId"):
        return str(rule["userId"]), None
    return None, None


def _conversation_from_response(response: Any) -> Optional[Dict[str, Any]]:
    """Return a conversation object from supported CRM response envelopes."""
    if not isinstance(response, dict):
        return None
    if "status" in response and (
        "assignee_id" in response
        or "team_id" in response
        or response.get("status") in ("open", "pending", "resolved", "closed")
    ):
        return response
    for key in ("data", "conversation", "payload"):
        nested = response.get(key)
        if isinstance(nested, dict):
            conversation = _conversation_from_response(nested)
            if conversation is not None:
                return conversation
    return None


def _transfer_confirmed(response: Any, assignee_id: Optional[str], team_id: Optional[str]) -> bool:
    conversation = _conversation_from_response(response)
    if not conversation or conversation.get("status") != "open":
        return False
    return _existing_destination_matches(conversation, assignee_id, team_id)


class QueueReadUnavailable(Exception):
    """Both reads failed for transient reasons."""


async def _read_queue(client, endpoint):
    """One bounded retry of a transient read. Writes are never retried here."""
    for attempt in range(2):
        try:
            return await asyncio.wait_for(client.get(endpoint=endpoint), timeout=6)
        except (httpx.HTTPError, TimeoutError) as exc:
            cause = exc.__cause__ if isinstance(exc.__cause__, httpx.HTTPError) else exc
            transient = isinstance(cause, (TimeoutError, httpx.TransportError)) or (
                isinstance(cause, httpx.HTTPStatusError)
                and cause.response.status_code in (500, 502, 503, 504)
            )
            if not transient:
                raise
            if attempt:
                raise QueueReadUnavailable from exc
            logger.warning("sofia.queue_transient_read")
            await asyncio.sleep(0.5)


async def _enter_queue(client, conversation_id, expected_contact=None):
    """Never repeat an ambiguous write. Require the CRM queue marker on readback."""
    path = f"/conversations/{conversation_id}"
    payload = {"status": "open", "bot_handoff": True, "queue_only": True}
    if expected_contact:
        payload["expected_contact_id"] = expected_contact
    try:
        response = await client.post(
            endpoint=f"{path}/toggle_status",
            json_data=payload,
        )
        if _queue_transfer_confirmed(response):
            # CRM's atomic endpoint returns only status and the two assignments.
            # Full responses must not contradict the identity bound to this turn.
            ack = response["data"]
            if (str(ack.get("id", conversation_id)) == str(conversation_id)
                    and (not expected_contact or "contact" not in ack
                         or str((ack.get("contact") or {}).get("id")) == expected_contact)):
                return True
    except Exception:
        logger.warning("sofia.queue_ack_missing")
    current = _conversation_from_response(await _read_queue(client, path))
    attrs = (current or {}).get("additional_attributes") or {}
    return bool(
        _queue_transfer_confirmed({"data": current})
        and str(current.get("id")) == str(conversation_id)
        and (not expected_contact or str((current.get("contact") or {}).get("id")) == expected_contact)
        and attrs.get("sofia_queue_since")
    )


def _queue_transfer_confirmed(response: Any) -> bool:
    conversation = response.get("data") if isinstance(response, dict) else None
    return bool(
        isinstance(conversation, dict)
        and conversation.get("status") == "open"
        and "assignee_id" in conversation
        and conversation["assignee_id"] is None
        and "team_id" in conversation
        and conversation["team_id"] is None
    )


def _existing_destination_matches(
    conversation: Dict[str, Any], assignee_id: Optional[str], team_id: Optional[str]
) -> bool:
    """Whether the CRM's current assignment is exactly the requested destination."""
    if assignee_id:
        return conversation.get("assignee_id") is not None and str(conversation["assignee_id"]) == str(assignee_id)
    return bool(team_id) and conversation.get("team_id") is not None and str(conversation["team_id"]) == str(team_id)


def create_transfer_to_human_tool(
    transfer_rules: Optional[List[Dict[str, Any]]] = None,
    queue_only: bool = False,
    bound_conversation: Optional[str] = None,
    bound_contact: Optional[str] = None,
) -> FunctionTool:
    """Create the transfer_to_human tool for transferring conversations to human agents.

    This tool transfers a conversation to a human agent, following transfer rules
    and considering agent availability and workload.

    Args:
        transfer_rules: Optional list of transfer rules from agent config.
                       Rules use target_type/target_id. Legacy transferTo/userId/teamId
                       is accepted temporarily for existing agents.
        queue_only: Open the conversation in the human queue without assigning an agent or team.
    """
    
    client = EvoCrmClient()
    default_transfer_rules = transfer_rules or []
    
    async def transfer_to_human(
        assignee_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        team_id: Optional[str] = None,
        route_key: Optional[str] = None,
        reason: Optional[str] = None,
        tool_context: Optional[ToolContext] = None,
    ) -> Dict[str, Any]:
        """Transfer a conversation to a human agent.
        
        Use this tool when:
        - The user explicitly requests to speak with a human agent
        - The conversation requires human expertise beyond the AI's capabilities
        - The user is frustrated or dissatisfied with automated responses
        - Complex issues require human judgment and empathy
        - The conversation involves sensitive topics that need human handling
        - Escalation is needed based on predefined transfer rules
        
        Transfer Rules:
        If transfer_rules are configured in the agent, use them to determine who to transfer to.
        Configured rules are authoritative. Select route_key when multiple routes
        are present; the server resolves its target type and ID.
        
        If no transfer_rules are configured, you must provide assignee_id or team_id.
        
    Args:
        assignee_id: The ID of the human agent to assign the conversation to (optional if transfer_rules are configured)
        conversation_id: The ID of the conversation to transfer (optional,
                        will be automatically extracted from conversation context)
        team_id: Optional team ID to assign the conversation to a team instead (optional if transfer_rules are configured)
        reason: Optional reason for the transfer (for logging and context)
        tool_context: The tool context containing session information (automatically provided)
            
        Returns:
            Dictionary with transfer status and details:
            {
                "status": "success" | "error",
                "message": "Human-readable message",
                "conversation_id": "...",
                "assignee_id": "...",
                "details": {...}
            }
        """
        try:
            # In ADK the session, not a generated argument, owns the conversation.
            effective_conversation_id = (
                _extract_conversation_id_from_metadata(tool_context)
                if tool_context is not None or queue_only else conversation_id
            )

            # Validate required parameters
            if queue_only and bound_conversation:
                # The runner validated both envelope identities for this invocation.
                effective_conversation_id = bound_conversation
            if not effective_conversation_id:
                return {
                    "status": "error", "queue_only": queue_only,
                    "message": "CRM conversation context is required. Do not infer a conversation ID or claim a transfer.",
                    "conversation_id": None,
                }

            if queue_only:
                try:
                    current_response = await _read_queue(client, f"/conversations/{effective_conversation_id}")
                    current_conversation = _conversation_from_response(current_response)
                    if bound_conversation and (
                        not current_conversation or str(current_conversation.get("id")) != bound_conversation
                        or not bound_contact or str((current_conversation.get("contact") or {}).get("id")) != bound_contact
                    ):
                        return {"status": "error", "queue_only": True, "reason": "identity_mismatch",
                                "message": "CRM conversation identity was not confirmed."}
                    if not current_conversation or current_conversation.get("status") not in ("pending", "open"):
                        return {
                            "status": "error", "queue_only": queue_only,
                            "message": "CRM could not confirm the current conversation status.",
                            "conversation_id": effective_conversation_id,
                        }
                    # An open conversation with a human destination may already be
                    # actively owned. Pending assignments can be stale after an AI
                    # re-open, so let the CRM's atomic queue guard decide whether to
                    # clear them while opening the conversation.
                    if current_conversation.get("status") == "open" and (
                        current_conversation.get("assignee_id") or current_conversation.get("team_id")
                    ):
                        return {
                            "status": "error", "queue_only": queue_only,
                            "message": "Conversation already has a human or team assignment.",
                            "conversation_id": effective_conversation_id,
                            "assignee_id": current_conversation.get("assignee_id"),
                            "team_id": current_conversation.get("team_id"),
                        }
                    # A repeated request after a confirmed write needs only the GET.
                    already_queued = (
                        bound_conversation and _queue_transfer_confirmed({"data": current_conversation})
                        and (current_conversation.get("additional_attributes") or {}).get("sofia_queue_since")
                    )
                    if not already_queued and not await _enter_queue(client, effective_conversation_id, bound_contact):
                        return {
                            "status": "error", "queue_only": queue_only,
                            "message": "CRM did not confirm the conversation open and unassigned in the human queue.",
                            "conversation_id": effective_conversation_id,
                        }
                    return {
                        "status": "success",
                        "message": "Conversation transferred to the human queue.",
                        "conversation_id": effective_conversation_id,
                        "assignee_id": None,
                        "team_id": None,
                        "terminal_handoff": True,
                        "queue_only": True,
                    }
                except Exception as exc:
                    logger.warning("sofia.queue_check_failed type=%s", type(exc).__name__)
                    return {
                        "status": "error", "queue_only": queue_only, "reason": "crm_read_unavailable",
                        "recover_queue": isinstance(exc, QueueReadUnavailable) and bool(bound_contact),
                        "message": "Could not verify queue entry.",
                        "conversation_id": effective_conversation_id,
                    }
            
            # Get transfer_rules from tool context if not provided during tool creation
            available_transfer_rules = default_transfer_rules
            if not available_transfer_rules and tool_context:
                available_transfer_rules = _extract_transfer_rules_from_metadata(tool_context)
            
            # Configured rules are authoritative. Model-supplied IDs cannot
            # override a route or turn a team ID into an assignee ID.
            effective_assignee_id: Optional[str] = None
            effective_team_id: Optional[str] = None
            if available_transfer_rules:
                rules = [
                    (f"route_{index}", rule)
                    for index, rule in enumerate(available_transfer_rules, 1)
                    if isinstance(rule, dict)
                ]
                if route_key:
                    selected = next(
                        (
                            rule
                            for generated_key, rule in rules
                            if str(rule.get("id", generated_key)) == route_key
                        ),
                        None,
                    )
                    if selected is None:
                        return {
                            "status": "error",
                            "message": "route_key does not match a configured transfer rule.",
                            "conversation_id": effective_conversation_id,
                        }
                elif len(rules) == 1:
                    selected = rules[0][1]
                else:
                    return {
                        "status": "error",
                        "message": "route_key is required when multiple transfer rules are configured.",
                        "conversation_id": effective_conversation_id,
                    }

                effective_assignee_id, effective_team_id = _resolve_transfer_target(selected)
                if not effective_assignee_id and not effective_team_id:
                    return {
                        "status": "error",
                        "message": "Configured transfer rule has an unsupported or incomplete target.",
                        "conversation_id": effective_conversation_id,
                    }
                reason = reason or selected.get("conditions", selected.get("instructions"))
            else:
                if assignee_id and team_id:
                    return {
                        "status": "error",
                        "message": "Provide only one transfer target.",
                        "conversation_id": effective_conversation_id,
                    }
                effective_assignee_id = assignee_id
                effective_team_id = team_id
            
            # Validate that we have either assignee_id or team_id
            if not effective_assignee_id and not effective_team_id:
                return {
                    "status": "error",
                    "message": (
                        "Either assignee_id or team_id is required. If multiple transfer "
                        "rules are configured, provide a valid route_key. Without "
                        "configured rules, provide exactly one target ID."
                    ),
                    "conversation_id": effective_conversation_id,
                }
            
            logger.info(
                f"Transferring conversation {effective_conversation_id} to agent {effective_assignee_id}"
                + (f" (team: {effective_team_id})" if effective_team_id else "")
                + (f" - Reason: {reason}" if reason else "")
            )
            
            # Prepare request body
            request_body: Dict[str, Any] = {"bot_handoff": True, "open_on_assignment": True}
            
            if effective_assignee_id:
                request_body["assignee_id"] = effective_assignee_id
            
            if effective_team_id:
                request_body["team_id"] = effective_team_id
            
            # Make API request to assign conversation
            endpoint = f"/conversations/{effective_conversation_id}/assignments"
            
            try:
                current_response = await client.get(
                    endpoint=f"/conversations/{effective_conversation_id}"
                )
                current_conversation = _conversation_from_response(current_response)
                if not current_conversation or current_conversation.get("status") not in ("pending", "open"):
                    return {
                        "status": "error",
                        "message": "CRM could not confirm the current conversation status and assignment.",
                        "conversation_id": effective_conversation_id,
                    }

                current_assignee_id = current_conversation.get("assignee_id")
                current_team_id = current_conversation.get("team_id")
                has_current_destination = bool(current_assignee_id or current_team_id)
                destination_matches = _existing_destination_matches(
                    current_conversation, effective_assignee_id, effective_team_id
                )
                if has_current_destination and not destination_matches:
                    return {
                        "status": "error",
                        "message": "Conversation already has a different human or team assignment. Existing assignment was preserved.",
                        "conversation_id": effective_conversation_id,
                        "assignee_id": current_assignee_id,
                        "team_id": current_team_id,
                    }
                if current_conversation.get("status") == "open" and destination_matches:
                    return {
                        "status": "success",
                        "message": "Conversation is already open and assigned to the requested destination.",
                        "conversation_id": effective_conversation_id,
                        "assignee_id": effective_assignee_id,
                        "team_id": effective_team_id,
                        "terminal_handoff": True,
                        "reason": reason,
                    }

                response = await client.post(
                    endpoint=endpoint,
                    json_data=request_body,
                )

                # The CRM rechecks the assignment under lock before opening the conversation.
                status_endpoint = f"/conversations/{effective_conversation_id}/toggle_status"
                status_body: Dict[str, Any] = {"status": "open", "bot_handoff": True}
                if effective_assignee_id:
                    status_body["assignee_id"] = effective_assignee_id
                if effective_team_id:
                    status_body["team_id"] = effective_team_id
                status_response = await client.post(
                    endpoint=status_endpoint,
                    json_data=status_body,
                )
                if not _transfer_confirmed(
                    status_response, effective_assignee_id, effective_team_id
                ):
                    return {
                        "status": "error",
                        "message": "CRM did not confirm the conversation as open and assigned to the requested destination.",
                        "conversation_id": effective_conversation_id,
                        "assignee_id": effective_assignee_id,
                        "team_id": effective_team_id,
                    }
                logger.info(f"CRM confirmed conversation {effective_conversation_id} open and assigned")
                
                logger.info(
                    f"Successfully transferred conversation {effective_conversation_id} to agent {effective_assignee_id}"
                    + (f" (team: {effective_team_id})" if effective_team_id else "")
                )
                
                # Extract assignee info from response if available
                assignee_name = None
                if isinstance(response, dict):
                    assignee_name = response.get("name") or response.get("full_name")
                
                success_message = (
                    f"Conversation {effective_conversation_id} successfully transferred"
                    + (f" to {assignee_name}" if assignee_name else f" to agent {effective_assignee_id}" if effective_assignee_id else "")
                    + (f" (team: {effective_team_id})" if effective_team_id else "")
                )
                
                if reason:
                    success_message += f". Reason: {reason}"
                
                return {
                    "status": "success",
                    "message": success_message,
                    "conversation_id": effective_conversation_id,
                    "assignee_id": effective_assignee_id,
                    "team_id": effective_team_id,
                    "terminal_handoff": True,
                    "reason": reason,
                    "details": response,
                }
                
            except Exception as api_error:
                error_message = str(api_error)
                
                # Provide more specific error messages
                if "404" in error_message or "not found" in error_message.lower():
                    error_message = (
                        f"Conversation {effective_conversation_id} or agent {effective_assignee_id} not found. "
                        "Please verify the IDs are correct."
                    )
                elif "401" in error_message or "unauthorized" in error_message.lower():
                    error_message = (
                        "Authentication failed. Please check EVOAI_CRM_API_TOKEN configuration."
                    )
                elif "400" in error_message or "bad request" in error_message.lower():
                    error_message = (
                        f"Invalid request. Please check conversation_id ({effective_conversation_id}) "
                        f"and assignee_id ({effective_assignee_id}) are valid UUIDs."
                    )
                
                logger.error(f"Failed to transfer conversation: {error_message}")
                
                return {
                    "status": "error",
                    "message": error_message,
                    "conversation_id": effective_conversation_id,
                    "assignee_id": effective_assignee_id,
                    "error": str(api_error),
                }
                
        except Exception as e:
            error_msg = f"Unexpected error transferring conversation: {str(e)}"
            logger.error(error_msg)
            return {
                "status": "error",
                "message": error_msg,
                "conversation_id": effective_conversation_id if 'effective_conversation_id' in locals() else None,
                "assignee_id": effective_assignee_id if 'effective_assignee_id' in locals() else None,
                "error": str(e),
            }
    
    # Set function metadata for better tool description
    transfer_to_human.__name__ = "transfer_to_human"
    
    # Build docstring with transfer rules information
    transfer_rules_doc = ""
    if default_transfer_rules:
        transfer_rules_doc = "\n\nConfigured Transfer Rules:\n"
        for i, rule in enumerate(default_transfer_rules, 1):
            target_type = rule.get("target_type", rule.get("transferTo", "unknown"))
            target_name = rule.get("target_name", rule.get("teamName", rule.get("userName", target_type)))
            route_key = rule.get("id", f"route_{i}")
            conditions = rule.get("conditions", rule.get("instructions", ""))
            transfer_rules_doc += f"  {i}. route_key={route_key}: transfer to {target_name}"
            if conditions:
                transfer_rules_doc += f" when {conditions}"
            transfer_rules_doc += "\n"
    
    transfer_to_human.__doc__ = f"""Transfer a conversation to a human agent.
    
    Use this tool when the user requests human assistance, when complex issues require
    human expertise, or when escalation is needed based on transfer rules.
    
    Configured transfer rules are authoritative. When multiple rules exist, pass
    the matching route_key. Without configured rules, provide exactly one target ID.{transfer_rules_doc}
    
    Args:
        conversation_id: The ID of the conversation to transfer (optional, auto-extracted)
        route_key: Configured route to use (required only when multiple rules exist)
        assignee_id: The ID of the human agent to assign to (optional if transfer_rules configured)
        team_id: Optional team ID to assign to a team instead (optional if transfer_rules configured)
        reason: Optional reason for transfer (for logging)
    
    Returns:
        Dictionary with transfer status and details
    """
    
    if queue_only:
        transfer_to_human.__doc__ = (
            "Place the current conversation in the shared human queue. Provide only the reason. "
            "Do not select any agent, route or team. Wait for confirmation before announcing queue entry."
        )
    if queue_only and bound_conversation:
        async def request_queue(reason: str, tool_context: ToolContext) -> Dict[str, Any]:
            """Solicite a fila humana nesta conversa. Informe só o motivo, sem dados pessoais."""
            return await transfer_to_human(tool_context=tool_context, reason=reason)

        request_queue.__name__ = "transfer_to_human"
        request_queue._sofia_bound_queue = bool(bound_contact)
        return FunctionTool(func=request_queue)
    return FunctionTool(func=transfer_to_human)
