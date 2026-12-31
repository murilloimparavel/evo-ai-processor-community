"""
┌──────────────────────────────────────────────────────────────────────────────┐
│ @author: Davidson Gomes                                                      │
│ @file: standard_runner.py                                                    │
│ Developed by: Davidson Gomes                                                 │
│ Creation date: May 17, 2025                                                  │
│ Contact: contato@evolution-api.com                                           │
├──────────────────────────────────────────────────────────────────────────────┤
│ @copyright © Evolution API 2025. All rights reserved.                        │
│ Licensed under the Apache License, Version 2.0                               │
│                                                                              │
│ You may not use this file except in compliance with the License.             │
│ You may obtain a copy of the License at                                      │
│                                                                              │
│    http://www.apache.org/licenses/LICENSE-2.0                                │
│                                                                              │
│ Unless required by applicable law or agreed to in writing, software          │
│ distributed under the License is distributed on an "AS IS" BASIS,            │
│ WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.     │
│ See the License for the specific language governing permissions and          │
│ limitations under the License.                                               │
├──────────────────────────────────────────────────────────────────────────────┤
│ @important                                                                   │
│ For any future changes to the code in this file, it is recommended to        │
│ include, together with the modification, the information of the developer    │
│ who changed it and the date of modification.                                 │
└──────────────────────────────────────────────────────────────────────────────┘
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from google.adk.sessions import DatabaseSessionService
from google.adk.memory.base_memory_service import BaseMemoryService
from google.adk.artifacts.in_memory_artifact_service import InMemoryArtifactService
from src.utils.logger import setup_logger
from src.core.exceptions import AgentNotFoundError, InternalServerError
from src.services.adk.runners.runner_utils import RunnerUtils, convert_sets
from sqlalchemy.orm import Session
from typing import Optional, Dict, Any
from src.services.session_service import create_execution_metrics
from src.schemas.schemas import ExecutionMetricsCreate
from src.evo_extension_points import (
    ExecutionMetrics,
    capability_gate,
    impl_for as ep_impl_for,
    runtime_context,
    usage_reporter,
)
import asyncio
import re
import json
import uuid
import hashlib

logger = setup_logger(__name__)

_INVALID_REPLIES = {"no response captured.", "no response", "no content to process"}


def _isolate_protected_agent(root_agent, knowledge_enabled: bool = True):
    from google.adk.agents import LlmAgent

    if not isinstance(root_agent, LlmAgent) or root_agent.sub_agents:
        raise ValueError('Protected execution requires a single root LLM agent')
    search_tools = [tool for tool in root_agent.tools if getattr(tool, 'name', None) == 'search_crm_knowledge']
    if knowledge_enabled and len(search_tools) != 1:
        raise ValueError('Protected knowledge tool unavailable')
    if not knowledge_enabled:
        # A stale or shared builder object must not leak the tool across grants.
        search_tools = []
    root_agent.tools = search_tools
    if isinstance(root_agent.instruction, str):
        root_agent.instruction = root_agent.instruction.replace('{_system_data}', '')
    for callback in ('before_agent_callback', 'after_agent_callback', 'before_model_callback',
                     'after_model_callback', 'before_tool_callback', 'after_tool_callback'):
        if hasattr(root_agent, callback):
            setattr(root_agent, callback, None)
    snapshot = {'name': root_agent.name, 'instruction': root_agent.instruction,
                'model': str(getattr(root_agent.model, 'model', root_agent.model)),
                'tools': [tool.name for tool in search_tools]}
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def _sendable_text(value: Any) -> bool:
    return (
        isinstance(value, str) and bool(value.strip())
        and value.strip().lower() not in _INVALID_REPLIES
        and not value.strip().lower().startswith("agent escalated:")
    )


def _agent_event_text(event: Any) -> str:
    """Collect only visible text from an agent event, never tool payloads."""
    content = getattr(event, "content", None)
    if not content or getattr(content, "role", None) != "model":
        return ""
    parts = getattr(content, "parts", None) or []
    return "\n".join(
        part.text.strip() for part in parts
        if getattr(part, "text", None) and not getattr(part, "thought", False)
        and not getattr(part, "function_call", None)
        and not getattr(part, "function_response", None)
    ).strip()


async def _recover_agent_reply(model: Any, customer_text: str, history: list, terminal_handoff: bool) -> str:
    """One isolated, tool-free model turn; never touches the customer session."""
    from google.adk.agents.llm_agent import LlmAgent
    from google.adk.runners import InMemoryRunner
    from google.genai.types import Content, Part

    tool_results = []
    for event in history:
        for part in (event.get("content") or {}).get("parts", []):
            response = part.get("function_response") if isinstance(part, dict) else None
            if isinstance(response, dict):
                tool_results.append(response)
    recovery_agent = LlmAgent(
        name="reply_recovery",
        model=model,
        instruction=(
            "Escreva somente uma mensagem curta, em português, para o cliente. "
            "Use apenas os fatos explícitos abaixo. Não afirme disponibilidade, preço, "
            "reserva ou ação que não esteja confirmada nos resultados. Não execute ações. "
            "Se não houver informação suficiente, peça esclarecimento. "
            + ("O atendimento humano foi confirmado; avise que a equipe continuará aqui. " if terminal_handoff else "")
        ),
        tools=[],
    )
    runner = InMemoryRunner(agent=recovery_agent, app_name="reply_recovery")
    session = await runner.session_service.create_session(app_name="reply_recovery", user_id="recovery")
    prompt = json.dumps({
        "mensagem_cliente": customer_text[:2000],
        "resultados_ferramentas": tool_results[-5:],
    }, ensure_ascii=False, default=str)[:8000]

    async def collect() -> str:
        response = ""
        async for event in runner.run_async(
            user_id="recovery", session_id=session.id,
            new_message=Content(role="user", parts=[Part(text=prompt)]),
        ):
            candidate = _agent_event_text(event)
            if event.is_final_response() and _sendable_text(candidate):
                response = candidate
        return response

    return await asyncio.wait_for(collect(), timeout=12)


def _event_has_successful_terminal_handoff(event_dict: Dict[str, Any]) -> bool:
    """Recognize a successful CRM handoff tool result in a serialized ADK event."""
    if event_dict.get("partial") or event_dict.get("author") in ("user", "system", "human_agent"):
        return False
    content = event_dict.get("content")
    parts = content.get("parts", []) if isinstance(content, dict) else []
    for part in parts:
        function_response = part.get("function_response") if isinstance(part, dict) else None
        if not isinstance(function_response, dict) or function_response.get("name") != "transfer_to_human":
            continue
        response = function_response.get("response")
        if isinstance(response, dict) and response.get("status") == "success" and response.get("terminal_handoff") is True:
            return True
    return False


def _event_has_queue_result(event_dict: Dict[str, Any], *, failed: bool = False, recoverable: bool = False) -> bool:
    """Recognize only an explicitly confirmed queue-only transfer result."""
    if event_dict.get("partial") or event_dict.get("author") in ("user", "system", "human_agent"):
        return False
    content = event_dict.get("content")
    parts = content.get("parts", []) if isinstance(content, dict) else []
    for part in parts:
        function_response = part.get("function_response") if isinstance(part, dict) else None
        if not isinstance(function_response, dict) or function_response.get("name") != "transfer_to_human":
            continue
        response = function_response.get("response")
        if failed and isinstance(response, dict) and response.get("queue_only") is True and response.get("status") == "error":
            if not recoverable or response.get("recover_queue") is True:
                return True
        if (
            isinstance(response, dict)
            and response.get("status") == "success"
            and response.get("terminal_handoff") is True
            and response.get("queue_only") is True
            and not failed
        ):
            return True
    return False


def _queue_reply(text: str, confirmed: bool, failed: bool, *, now: Optional[datetime] = None) -> str:
    from src.services.adk.sofia_public import ReplyKind, classify
    kind = classify("", confirmed=confirmed, failed=failed)
    if kind is ReplyKind.QUEUE_CONFIRMED:
        zone = ZoneInfo("America/Sao_Paulo")
        local = datetime.now(zone) if now is None else now.astimezone(zone)
        notice = (
            "Sua conversa entrou na fila de atendimento humano. "
            "Nossa equipe atende todos os dias, das 9h às 20h, no horário de Brasília."
        )
        if 9 <= local.hour < 20:
            return notice
        day = "hoje" if local.hour < 9 else "amanhã"
        return (
            f"{notice} Nossa equipe entrará em contato por aqui {day} às 9h. "
            "Em casos excepcionais, o atendimento pode ser antecipado."
        )
    if kind is ReplyKind.QUEUE_UNVERIFIED:
        logger.error("sofia.queue_unverified")
        from src.services.adk.sofia_public import QUEUE_REQUEST_NOTICE
        return QUEUE_REQUEST_NOTICE
    return text


def _apply_inactivity_action_reply(
    reply: str,
    metadata: Optional[Dict[str, Any]],
    terminal_handoff: bool = False,
) -> str:
    """Use a safe deterministic follow-up unless a terminal handoff succeeded."""
    metadata = metadata or {}
    if terminal_handoff or metadata.get("evoai_crm_event") != "inactivity_action":
        return reply
    return "Posso ajudar em mais alguma coisa?"


def _should_persist_agent_event_to_memory(
    load_memory_enabled: bool, is_inactivity_action: bool
) -> bool:
    """Synthetic inactivity turns never enter shared agent memory."""
    return load_memory_enabled and not is_inactivity_action


async def _remember_public_reply(db, memory, agent_id, user_id, inactivity, text):
    """CRCN memory has one writer after routing, recovery and queue confirmation."""
    from src.services.agent_service import get_agent
    try:
        agent = await get_agent(db, agent_id)
        config = agent.config if agent and isinstance(agent.config, dict) else {}
        if text and _should_persist_agent_event_to_memory(config.get("load_memory", False), inactivity):
            await memory.add_event_to_memory(
                app_name=agent_id, user_id=user_id, role="agent", content=text,
                memory_base_config_id=config.get("memory_base_config_id"),
                short_term_max_messages=config.get("memory_short_term_max_messages"),
                compression_interval=config.get("memory_medium_term_compression_interval"),
            )
    except Exception:
        logger.warning("sofia.public_memory_write_failed")


class StandardRunner:
    """Runner for non-streaming agent execution."""

    def __init__(self, db: Session):
        self.db = db
        self.utils = RunnerUtils(db)

    async def run_agent(
        self,
        agent_id: str,
        external_id: str,
        message: str,
        session_service: DatabaseSessionService,
        artifacts_service: InMemoryArtifactService,
        memory_service: Optional[BaseMemoryService] = None,
        session_id: Optional[str] = None,
        timeout: float = 60.0,
        files: Optional[list] = None,
        metadata: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        *, built_agent=None,
    ) -> Dict[str, Any]:
        """Execute a non-streaming agent request."""
        try:
            logger.info(
                f"Starting execution of agent {agent_id} for external_id {external_id}"
            )
            is_inactivity_action = (metadata or {}).get("evoai_crm_event") == "inactivity_action"

            # Extension point: capability gate. Community default returns True
            # for every capability, so behavior is unchanged unless a consumer
            # mounts a denying gate. Denial short-circuits with a structured
            # error code rather than a fake agent reply.
            capability = (metadata or {}).get("capability")
            if capability and not capability_gate.is_enabled(
                capability, context=metadata
            ):
                logger.warning(
                    f"capability_gate denied capability={capability!r} for"
                    f" agent={agent_id} external_id={external_id}"
                )
                return {
                    "error": "capability_denied",
                    "capability": capability,
                    "message_history": [],
                }

            # Extension point: runtime context resolution. Default returns
            # None; consumer overrides return an operational context id that
            # is logged here and (in a follow-up) propagated into metrics.
            context_id = runtime_context.current_context_id(metadata)
            if context_id:
                logger.info(
                    f"runtime_context resolved id={context_id!r}"
                    f" for agent={agent_id}"
                )

            # Get and build agent
            root_agent, state_params = built_agent or await self.utils.get_and_build_agent(agent_id)
            is_sofia = (getattr(root_agent, "name", "") or "").endswith("_crcn")
            from src.services.knowledge_runtime.retrieval import current_dispatch
            protected_dispatch = current_dispatch()
            config_sha256 = None
            if protected_dispatch:
                from google.adk.sessions import InMemorySessionService
                config_sha256 = _isolate_protected_agent(root_agent, protected_dispatch.knowledge_enabled)
                session_service = InMemorySessionService()
                memory_service = None
                metadata = {}
            if is_inactivity_action:
                self._disable_agent_tools(root_agent)
            elif is_sofia and not protected_dispatch:
                from src.services.adk.sofia_turn import scope_queue
                scope_queue(root_agent, metadata, external_id, user_id)

            # Setup session
            adk_session_id = self.utils.create_session_id(
                external_id, agent_id, session_id
            )

            # Configure Runner
            agent_runner = self.utils.create_runner(
                root_agent, agent_id, session_service, artifacts_service, memory_service
            )

            # Get or create session
            # Use user_id (contact_id) if provided, otherwise fallback to external_id (conversation UUID)
            effective_user_id = user_id if user_id else external_id
            if protected_dispatch:
                session = await session_service.create_session(app_name=agent_id, user_id=effective_user_id, session_id=adk_session_id)
            else:
                session = await self.utils.get_or_create_session(
                    session_service, agent_id, effective_user_id, adk_session_id
                )

            # Setup session state
            await self.utils.setup_session_state(
                session_service, session, message, state_params, metadata
            )

            # Process files
            file_parts, transcribed_texts = await self.utils.process_files(
                files, artifacts_service, agent_id, external_id, adk_session_id
            )

            # Save user message to memory individually (FIFO) before processing
            if memory_service and hasattr(memory_service, "add_event_to_memory"):
                try:
                    # Get agent from database to extract config
                    from src.services.agent_service import get_agent
                    agent = await get_agent(self.db, agent_id)
                    
                    # Check if load_memory is enabled
                    load_memory_enabled = False
                    memory_base_config_id = None
                    short_term_max_messages = None
                    compression_interval = None

                    if agent:
                        if agent.config:
                            agent_config = agent.config if isinstance(agent.config, dict) else {}
                            if isinstance(agent_config, dict):
                                load_memory_enabled = agent_config.get("load_memory", False)
                                memory_base_config_id = agent_config.get("memory_base_config_id")
                                short_term_max_messages = agent_config.get("memory_short_term_max_messages")
                                compression_interval = agent_config.get("memory_medium_term_compression_interval")

                    # Only save to memory if load_memory is enabled
                    if load_memory_enabled and not is_inactivity_action:
                        # Combine message with transcribed texts
                        user_content = message
                        if transcribed_texts:
                            user_content += "\n\n" + "\n\n".join(transcribed_texts)

                        if user_content.strip():
                            await memory_service.add_event_to_memory(
                                app_name=agent_id,
                                user_id=effective_user_id,
                                role="user",
                                content=user_content,
                                memory_base_config_id=memory_base_config_id,
                                short_term_max_messages=short_term_max_messages,
                                compression_interval=compression_interval,
                            )
                except Exception as e:
                    logger.debug(f"Could not save user message to memory: {e}")

            # Preload memory if enabled (before processing user message)
            if memory_service:
                try:
                    from src.services.agent_service import get_agent
                    agent = await get_agent(self.db, agent_id)
                    if agent and agent.config:
                        agent_config = agent.config if isinstance(agent.config, dict) else {}
                        if (
                            not is_inactivity_action
                            and isinstance(agent_config, dict)
                            and agent_config.get("preload_memory")
                            and agent_config.get("load_memory")
                        ):
                            logger.info(f"Preloading memory for agent {agent_id}, user {effective_user_id}")
                            # Call memory load endpoint directly via HTTP to get medium_term summaries
                            from src.services.memory_service import HttpMemoryService
                            from src.config.settings import settings
                            import httpx
                            
                            if isinstance(memory_service, HttpMemoryService):
                                memory_base_config_id = agent_config.get("memory_base_config_id")

                                # Call /memory/load endpoint directly (preload mode - empty query returns medium_term summaries)
                                try:
                                    base_url = settings.KNOWLEDGE_SERVICE_URL.rstrip("/")
                                    url = f"{base_url}/memory/load"

                                    params = {
                                        "app_name": agent_id,
                                        "user_id": effective_user_id,
                                        "query": "",  # Empty query loads medium_term summaries
                                        "max_results": 10,
                                    }

                                    headers = {
                                        "Content-Type": "application/json",
                                        "Accept": "application/json",
                                    }
                                    
                                    # Add service token for service-to-service authentication
                                    if settings.KNOWLEDGE_SERVICE_API_TOKEN:
                                        headers["X-Service-Token"] = settings.KNOWLEDGE_SERVICE_API_TOKEN
                                    
                                    if memory_base_config_id:
                                        headers["x-memory-base-config-id"] = str(memory_base_config_id)
                                    
                                    async with httpx.AsyncClient(timeout=30.0) as client:
                                        response = await client.get(url, params=params, headers=headers)
                                        response.raise_for_status()
                                        response_data = response.json()
                                    
                                    memory_results = response_data.get("memories", [])
                                    total = response_data.get("total", 0)
                                    
                                    if memory_results:
                                        logger.info(f"Preloaded {len(memory_results)} memory summaries for agent {agent_id}")
                                        
                                        # Add preloaded memories as system events to the session
                                        # This makes them available to the LLM as context
                                        from google.adk.events import Event
                                        from google.genai.types import Content, Part
                                        import time
                                        
                                        # Combine all memory summaries into a single context message
                                        memory_context_parts = []
                                        memory_context_parts.append("Previous conversation context:\n\n")
                                        
                                        for idx, memory in enumerate(memory_results, 1):
                                            memory_content = memory.get("content", "")
                                            memory_metadata = memory.get("metadata", {})
                                            memory_timestamp = memory.get("timestamp")
                                            
                                            if memory_content:
                                                memory_context_parts.append(f"--- Summary {idx} ---\n")
                                                memory_context_parts.append(f"{memory_content}\n")
                                                if memory_timestamp:
                                                    memory_context_parts.append(f"(Date: {memory_timestamp})\n")
                                                memory_context_parts.append("\n")
                                        
                                        if len(memory_context_parts) > 1:  # More than just the header
                                            memory_context_text = "".join(memory_context_parts).strip()
                                            
                                            # Create a system event with the memory context
                                            memory_event = Event(
                                                invocation_id=f"preload_memory_{int(time.time())}",
                                                author="system",
                                                content=Content(
                                                    role="system",
                                                    parts=[Part(text=memory_context_text)]
                                                ),
                                                timestamp=time.time(),
                                            )
                                            
                                            # Add the event to the session
                                            await session_service.append_event(session, memory_event)
                                            logger.debug(f"Added {len(memory_results)} memory summaries to session context")
                                    else:
                                        logger.debug(f"No memory summaries found for preload (agent {agent_id}, user {effective_user_id})")
                                except Exception as e:
                                    logger.warning(f"Could not preload memory: {e}")
                        
                        # Preload knowledge if enabled (before processing user message)
                        if isinstance(agent_config, dict) and agent_config.get("preload_knowledge") and agent_config.get("load_knowledge"):
                            logger.info(f"Preloading knowledge for agent {agent_id}")
                            try:
                                from src.config.settings import settings
                                import httpx
                                
                                knowledge_tags = agent_config.get("knowledge_tags")
                                knowledge_base_config_id = agent_config.get("knowledge_base_config_id")
                                knowledge_max_results = agent_config.get("knowledge_max_results", 5)

                                # Call /knowledge/search endpoint directly for preload
                                base_url = settings.KNOWLEDGE_SERVICE_URL.rstrip("/")
                                url = f"{base_url}/knowledge/search"

                                # Use a general query for preload context
                                payload = {
                                    "query": "general context and information",
                                    "tags": knowledge_tags or [],
                                    "max_results": knowledge_max_results,
                                }

                                headers = {
                                    "Content-Type": "application/json",
                                    "Accept": "application/json",
                                }
                                
                                # Add service token for service-to-service authentication
                                if settings.KNOWLEDGE_SERVICE_API_TOKEN:
                                    headers["X-Service-Token"] = settings.KNOWLEDGE_SERVICE_API_TOKEN
                                
                                if knowledge_base_config_id:
                                    headers["x-knowledge-base-config-id"] = str(knowledge_base_config_id)
                                
                                async with httpx.AsyncClient(timeout=30.0) as client:
                                    response = await client.post(url, json=payload, headers=headers)
                                    response.raise_for_status()
                                    response_data = response.json()
                                
                                knowledge_results = response_data.get("results", [])
                                total = response_data.get("total", 0)
                                
                                if knowledge_results:
                                    logger.info(f"Preloaded {len(knowledge_results)} knowledge entries for agent {agent_id}")
                                    
                                    # Add preloaded knowledge as system events to the session
                                    from google.adk.events import Event
                                    from google.genai.types import Content, Part
                                    import time
                                    
                                    # Combine all knowledge entries into a single context message
                                    knowledge_context_parts = []
                                    knowledge_context_parts.append("Preloaded knowledge base context:\n\n")
                                    
                                    for idx, result in enumerate(knowledge_results, 1):
                                        knowledge = result.get("knowledge", {})
                                        knowledge_title = knowledge.get("title", "")
                                        knowledge_content = knowledge.get("content", "")
                                        knowledge_description = knowledge.get("description", "")
                                        
                                        if knowledge_content:
                                            knowledge_context_parts.append(f"--- Knowledge Entry {idx} ---\n")
                                            if knowledge_title:
                                                knowledge_context_parts.append(f"Title: {knowledge_title}\n")
                                            if knowledge_description:
                                                knowledge_context_parts.append(f"Description: {knowledge_description}\n")
                                            knowledge_context_parts.append(f"Content: {knowledge_content}\n")
                                            knowledge_context_parts.append("\n")
                                    
                                    if len(knowledge_context_parts) > 1:  # More than just the header
                                        knowledge_context_text = "".join(knowledge_context_parts).strip()
                                        
                                        # Create a system event with the knowledge context
                                        knowledge_event = Event(
                                            invocation_id=f"preload_knowledge_{int(time.time())}",
                                            author="system",
                                            content=Content(
                                                role="system",
                                                parts=[Part(text=knowledge_context_text)]
                                            ),
                                            timestamp=time.time(),
                                        )
                                        
                                        # Add the event to the session
                                        await session_service.append_event(session, knowledge_event)
                                        logger.debug(f"Added {len(knowledge_results)} knowledge entries to session context")
                                else:
                                    logger.debug(f"No knowledge entries found for preload (agent {agent_id})")
                            except Exception as e:
                                logger.warning(f"Could not preload knowledge: {e}")
                except Exception as e:
                    logger.debug(f"Could not check preload config: {e}")

            # Create content with transcribed audio if available
            if transcribed_texts:
                content = self.utils.create_content_with_transcribed_audio(
                    message, file_parts, transcribed_texts
                )
            else:
                content = self.utils.create_content(message, file_parts)

            # If content is None (empty message/transcription), skip processing
            if content is None:
                logger.info(
                    "No meaningful content to process, skipping agent execution"
                )
                return {
                    "final_response": "No content to process",
                    "message_history": [],
                }

            # Run agent and collect response
            final_response_text = ""
            message_history = []
            terminal_handoff = False
            queue_handoff = False
            queue_failed = False
            recover_queue = False

            try:
                total_prompt_tokens = 0
                total_candidate_tokens = 0
                total_tokens = 0

                events_async = agent_runner.run_async(
                    user_id=effective_user_id,
                    session_id=adk_session_id,
                    new_message=content,
                )

                async for event in events_async:
                    if event.usage_metadata:
                        total_prompt_tokens += (
                            event.usage_metadata.prompt_token_count or 0
                        )
                        total_candidate_tokens += (
                            event.usage_metadata.candidates_token_count or 0
                        )
                        total_tokens += event.usage_metadata.total_token_count or 0

                    if event.content and event.content.parts:
                        # Handle both Pydantic v2 (model_dump) and older versions
                        if hasattr(event, "model_dump"):
                            event_dict = event.model_dump()
                        elif hasattr(event, "dict"):
                            event_dict = event.dict()
                        else:
                            event_dict = event.__dict__
                        event_dict = convert_sets(event_dict)
                        message_history.append(event_dict)
                        if is_sofia and any(part.function_call or part.function_response for part in event.content.parts):
                            # A later action supersedes an earlier agent's provisional text.
                            final_response_text = ""

                        # Carry a trusted terminal-handoff signal only when the
                        # CRM transfer tool itself returned a successful result.
                        terminal_handoff = terminal_handoff or _event_has_successful_terminal_handoff(event_dict)
                        queue_handoff = queue_handoff or _event_has_queue_result(event_dict)
                        if is_sofia and event_dict.get("author") not in (None, "user", "system"):
                            recover_queue = recover_queue or _event_has_queue_result(event_dict, failed=True, recoverable=True)
                        queue_failed = queue_failed or _event_has_queue_result(event_dict, failed=True)
                        
                        # Save event to memory individually (FIFO)
                        if not is_sofia and memory_service and hasattr(memory_service, "add_event_to_memory"):
                            try:
                                # Extract text from event
                                event_text = ""
                                if event.content.parts:
                                    for part in event.content.parts:
                                        if hasattr(part, "text") and part.text:
                                            event_text += part.text + " "
                                    event_text = event_text.strip()
                                
                                if event_text:
                                    # Get agent from database to check if load_memory is enabled
                                    from src.services.agent_service import get_agent
                                    agent = await get_agent(self.db, agent_id)
                                    
                                    # Check if load_memory is enabled
                                    load_memory_enabled = False
                                    memory_base_config_id = None
                                    short_term_max_messages = None
                                    compression_interval = None

                                    if agent:
                                        if agent.config:
                                            agent_config = agent.config if isinstance(agent.config, dict) else {}
                                            if isinstance(agent_config, dict):
                                                load_memory_enabled = agent_config.get("load_memory", False)
                                                memory_base_config_id = agent_config.get("memory_base_config_id")
                                                short_term_max_messages = agent_config.get("memory_short_term_max_messages")
                                                compression_interval = agent_config.get("memory_medium_term_compression_interval")

                                    # Only save to memory if load_memory is enabled
                                    if _should_persist_agent_event_to_memory(
                                        load_memory_enabled, is_inactivity_action
                                    ):
                                        # Determine role (agent response)
                                        role = "agent"

                                        await memory_service.add_event_to_memory(
                                            app_name=agent_id,
                                            user_id=effective_user_id,
                                            role=role,
                                            content=event_text,
                                            memory_base_config_id=memory_base_config_id,
                                            short_term_max_messages=short_term_max_messages,
                                            compression_interval=compression_interval,
                                        )
                            except Exception as e:
                                logger.debug(f"Could not save event to memory: {e}")

                    if is_sofia:
                        from src.services.adk.sofia_public import visible_final
                        candidate = visible_final(event)
                        if _sendable_text(candidate):
                            final_response_text = candidate
                    else:
                        event_text = _agent_event_text(event)
                        if _sendable_text(event_text) and event.is_final_response():
                            final_response_text = event_text

                    if event.actions and event.actions.escalate:
                        logger.warning("Agent escalated without a customer-facing final response")
                        final_response_text = ""
                        break

                logger.info(
                    f"Session tokens: {total_tokens} (prompt={total_prompt_tokens},"
                    f" candidates={total_candidate_tokens})"
                )

                if not _sendable_text(final_response_text) and not (queue_failed or queue_handoff):
                    if hasattr(root_agent, "model"):
                        try:
                            final_response_text = await _recover_agent_reply(
                                root_agent.model,
                                "\n".join([message, *transcribed_texts]),
                                message_history,
                                terminal_handoff,
                            )
                        except Exception:
                            logger.exception("Single reply-recovery attempt failed")
                        # A tool-free recovery cannot establish reservation identity
                        # or verify inventory. Do not let it invent a booking link.
                        if is_sofia and re.search(r"(?i)https?://|centraldereservascaldas\.com", final_response_text or ""):
                            final_response_text = "Pode confirmar qual hospedagem deseja consultar?"
                if not _sendable_text(final_response_text):
                    logger.warning("Agent ended without sendable text; using bounded recovery reply")
                    final_response_text = (
                        "Seu atendimento já foi encaminhado para nossa equipe. "
                        "Em breve, uma pessoa continuará a conversa por aqui."
                        if terminal_handoff else
                        "Desculpe, não consegui concluir minha resposta agora. "
                        "Pode me enviar sua mensagem novamente?"
                    )

                final_response_text = _apply_inactivity_action_reply(
                    final_response_text, metadata, terminal_handoff
                )
                if not (is_inactivity_action or terminal_handoff or queue_handoff or queue_failed):
                    from src.services.adk.sofia_quotes import commercial_reply
                    final_response_text = commercial_reply(
                        getattr(root_agent, "name", None), message, final_response_text,
                        plain_text=not (file_parts or transcribed_texts),
                    )
                if is_sofia and not (queue_handoff or queue_failed):
                    from src.services.adk.sofia_public import public_reply
                    final_response_text = public_reply(
                        "\n".join([message, *transcribed_texts]), final_response_text
                    )

                # Only trusted tool results can generate the CRM queue receipt.
                final_response_text = _queue_reply(final_response_text, queue_handoff, queue_failed)
                if is_sofia and memory_service and hasattr(memory_service, "add_event_to_memory"):
                    await _remember_public_reply(
                        self.db, memory_service, agent_id, effective_user_id,
                        is_inactivity_action, final_response_text,
                    )

                try:
                    if not hasattr(root_agent, "model"):
                        model_str = "external"
                    else:
                        # Handle both Pydantic v2 (model_dump) and older versions
                        if hasattr(root_agent.model, "model_dump"):
                            model_dict = root_agent.model.model_dump()
                        elif hasattr(root_agent.model, "dict"):
                            model_dict = root_agent.model.dict()
                        else:
                            model_dict = root_agent.model.__dict__
                        model_str = model_dict.get("model", str(root_agent.model))
                    metrics_data = ExecutionMetricsCreate(
                        agent_id=uuid.UUID(agent_id),
                        session_id=adk_session_id,
                        user_id=effective_user_id,
                        llm_model=str(model_str),
                        prompt_tokens=total_prompt_tokens,
                        candidate_tokens=total_candidate_tokens,
                        cost=0.0,
                        total_tokens=total_tokens,
                    )
                    create_execution_metrics(self.db, metrics_data)
                except Exception as e:
                    logger.error(f"Error creating execution metrics: {e}")

                # Extension point: usage reporter. Always called after the
                # local persistence above; default is a no-op. A misbehaving
                # consumer cannot break the run — we swallow the exception
                # and log with full context.
                try:
                    usage_reporter.report_execution(
                        ExecutionMetrics(
                            execution_id=adk_session_id,
                            prompt_tokens=total_prompt_tokens,
                            candidate_tokens=total_candidate_tokens,
                            total_tokens=total_tokens,
                            cost=0.0,
                        )
                    )
                except Exception:
                    logger.exception(
                        "usage_reporter.report_execution failed for"
                        f" execution_id={adk_session_id!r}"
                        f" impl={ep_impl_for('usage_reporter')!r}"
                    )

            except Exception as e:
                logger.error(f"Error processing request: {str(e)}")
                raise InternalServerError(str(e)) from e

            # Note: We no longer save the entire session to memory at the end
            # Events are saved individually during execution (FIFO)

            logger.info("Agent execution completed successfully")
            return {
                "final_response": final_response_text,
                # A2A must not turn earlier ADK notes into selectable UI artifacts.
                "message_history": [] if is_sofia else message_history,
                "terminal_handoff": terminal_handoff,
                "recover_queue": recover_queue and not terminal_handoff and not queue_handoff and not is_inactivity_action,
                "knowledge_config_sha256": config_sha256,
            }

        except AgentNotFoundError as e:
            logger.error(f"Agent not found: {str(e)}")
            raise e
        except Exception as e:
            logger.error(f"Internal error processing request: {str(e)}", exc_info=True)
            raise InternalServerError(str(e))

    @staticmethod
    def _disable_agent_tools(root_agent) -> None:
        """Disable tools throughout this per-request agent tree for follow-ups."""
        stack = [root_agent]
        visited = set()

        while stack:
            agent = stack.pop()
            if agent is None or id(agent) in visited:
                continue
            visited.add(id(agent))

            if hasattr(agent, "tools"):
                agent.tools = []

            stack.extend(getattr(agent, "sub_agents", None) or [])
