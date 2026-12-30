"""Retry only a failed generation, never the ADK turn or a tool."""
import asyncio
import logging

from google.adk.models.lite_llm import LiteLLMClient
from litellm.exceptions import APIError

logger = logging.getLogger(__name__)


class SofiaProvider(LiteLLMClient):
    async def acompletion(self, model, messages, tools, **kwargs):
        try:
            return await super().acompletion(model, messages, tools, **kwargs)
        except APIError as exc:
            if (kwargs.get("stream") or not model.startswith("openrouter/")
                    or "the provider failed during generation" not in str(exc).lower()
                    or getattr(exc, "status_code", None) in (400, 401, 403, 429)):
                raise

        logger.warning("sofia.generation_retry reason=provider_generation_failed attempt=2")
        await asyncio.sleep(0.5)
        return await super().acompletion(model, messages, tools, **kwargs)
