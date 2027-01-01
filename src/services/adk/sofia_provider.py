"""Retry a failed generation, never the ADK turn or a tool."""
import asyncio
import json
import logging
import math

from google.adk.models.lite_llm import LiteLLMClient, _split_message_content_and_tool_calls
from jsonschema import Draft202012Validator
from litellm import ModelResponse
from litellm.exceptions import APIError
from referencing import Registry
from referencing.exceptions import Unresolvable

logger = logging.getLogger(__name__)


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def _finite_number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite number")
    return number


def _valid_generation(response, tools):
    """Validate all parallel calls before ADK can execute any of them."""
    functions = {t["function"]["name"]: t["function"] for t in tools or []
                 if isinstance(t, dict) and t.get("type") == "function" and t.get("function", {}).get("name")}
    for choice in getattr(response, "choices", []):
        seen = set()
        # ADK 2.5 also interprets inline calls, including DeepSeek's text format.
        try:
            _, calls = _split_message_content_and_tool_calls(choice.message)
        except (ValueError, TypeError, RecursionError):
            return False
        for call in calls:
            if call.type != "function" or not call.id or call.id in seen:
                return False
            seen.add(call.id)
            fn = functions.get(call.function.name)
            if fn is None:
                return False
            try:
                args = json.loads(call.function.arguments, object_pairs_hook=_unique_keys,
                                  parse_float=_finite_number, parse_constant=_finite_number)
                if not isinstance(args, dict):
                    return False
                schema = fn.get("parameters") or {"type": "object", "maxProperties": 0}
                # Function parameters describe named arguments. An unexpected
                # keyword would reach the Python callable even when types match.
                if "properties" in schema and "additionalProperties" not in schema and args.keys() - schema["properties"].keys():
                    return False
                # Never retrieve a remote schema during an inference.
                if not Draft202012Validator(schema, registry=Registry()).is_valid(args):
                    return False
            except (ValueError, TypeError, RecursionError, OverflowError, Unresolvable):
                return False
    return True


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
                response = await super().acompletion(model, messages, tools, **kwargs)
                if kwargs.get("stream") or not model.startswith("openrouter/") or _valid_generation(response, tools):
                    return response
                logger.warning("sofia.invalid_tool_arguments attempt=%d", attempt + 1)
                if attempt == len(delays):
                    # Discard the entire generation, including any text claiming success.
                    return ModelResponse(model=model, choices=[{
                        "index": 0, "finish_reason": "stop",
                        "message": {"role": "assistant", "content":
                                    "Posso pedir que nossa equipe confira isso com você aqui na conversa. Quer que eu faça isso?"},
                    }])
                await asyncio.sleep(delays[attempt])
                continue
            except APIError as exc:
                if (attempt == len(delays) or kwargs.get("stream") or not model.startswith("openrouter/")
                        or "the provider failed during generation" not in str(exc).lower()
                        or getattr(exc, "status_code", None) in (400, 401, 403, 429)):
                    raise
            logger.warning("sofia.generation_retry reason=provider_generation_failed attempt=%d", attempt + 2)
            await asyncio.sleep(delays[attempt])
