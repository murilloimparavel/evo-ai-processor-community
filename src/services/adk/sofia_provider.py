"""Retry a failed generation, never the ADK turn or a tool."""
import asyncio
import logging

from google.adk.models.lite_llm import LiteLLMClient
from litellm.exceptions import APIError

logger = logging.getLogger(__name__)


class SofiaProvider(LiteLLMClient):
    async def acompletion(self, model, messages, tools, **kwargs):
        # A tool result already in the transcript must not be recomputed. Allow
        # one longer backoff for this case, without switching model or provider.
        after_tool = bool(messages and isinstance(messages[-1], dict)
                          and messages[-1].get("role") == "tool"
                          and messages[-1].get("tool_call_id"))
        delays = (0.5, 3.0) if after_tool else (0.5,)
        for attempt in range(len(delays) + 1):
            try:
                return await super().acompletion(model, messages, tools, **kwargs)
            except APIError as exc:
                if (attempt == len(delays) or kwargs.get("stream") or not model.startswith("openrouter/")
                        or "the provider failed during generation" not in str(exc).lower()
                        or getattr(exc, "status_code", None) in (400, 401, 403, 429)):
                    raise
            logger.warning("sofia.generation_retry reason=provider_generation_failed attempt=%d", attempt + 2)
            await asyncio.sleep(delays[attempt])
