from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from typing import Any, Callable

from langchain_core.messages import AIMessage

from agent.trace import Span, set_model_io, trace_span, usage_from_message
from common import model_settings
from common.llm_provider import build_chat_model, resolve_model_config


class ModelCallError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True)
class ModelHandle:
    role: str  # gather | final | follow
    provider: str
    model: str
    client: Any
    temperature: float | None = None


@cache
def build_models() -> tuple[ModelHandle, ModelHandle]:
    return build_role_model("gather"), build_role_model("final")


def build_role_model(role: str) -> ModelHandle:
    try:
        spec = model_settings.get(role)
        config = resolve_model_config(provider=spec.provider, model_name=spec.model)
        client = build_chat_model(provider=config.provider, model_name=config.model, temperature=spec.temperature)
    except Exception as exc:
        raise ModelCallError(f"model_build_{type(exc).__name__.lower()}", f"{role}: {exc}") from exc
    return ModelHandle(role=role, provider=config.provider, model=config.model, client=client,
                       temperature=spec.temperature)


def call_with_tools(handle: ModelHandle, messages: list, tools: list) -> AIMessage:
    return _invoke(handle, messages, lambda: handle.client.bind_tools(tools).invoke(messages))


def call_text(handle: ModelHandle, messages: list) -> str:
    result = _invoke(handle, messages, lambda: handle.client.invoke(messages))
    return coerce_to_text(getattr(result, "content", result)).strip()


def _invoke(handle: ModelHandle, messages: list, invoke: Callable[[], Any]) -> Any:
    failure: Exception | None = None
    attributes = {"provider": handle.provider, "model": handle.model, "temperature": handle.temperature}
    with trace_span("llm", handle.role, attributes=attributes) as span:
        try:
            result = invoke()
        except Exception as exc:  # noqa: BLE001
            failure = exc
            span.fail(exc, code=_error_code(exc))
            set_model_io(span, messages, {"error": str(exc), "exception_type": type(exc).__name__})
        else:
            _record_result(span, messages, result)
    # Raised outside the span so trace_span does not overwrite the error code recorded above.
    if failure is not None:
        raise ModelCallError(_error_code(failure), str(failure)) from failure
    finish_reason = str((getattr(result, "response_metadata", None) or {}).get("finish_reason") or "stop").lower()
    if finish_reason not in ("stop", "tool_calls") and not getattr(result, "tool_calls", None):
        raise ModelCallError(f"model_{finish_reason}", "the output was cut off")
    return result


def _record_result(span: Span, messages: list, result: Any) -> None:
    """Record on the span what the provider reported about the call and what the model returned."""
    metadata = getattr(result, "response_metadata", None) or {}
    usage, consistent = usage_from_message(result)
    reported = {"response_model": metadata.get("model_name"), "finish_reason": metadata.get("finish_reason"),
                "usage": usage}
    span.attributes.update({key: value for key, value in reported.items() if value is not None})
    if not consistent:
        span.warn("usage_inconsistent")
    text = coerce_to_text(getattr(result, "content", result)).strip()
    span.output = {"chars": len(text), "tool_calls": len(getattr(result, "tool_calls", None) or [])}
    set_model_io(span, messages, result)


def _error_code(exc: Exception) -> str:
    return f"model_{type(exc).__name__.lower()}"


def coerce_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [_part_text(part) for part in content]
        return "\n".join(text for text in texts if text is not None)
    return "" if content is None else str(content)


def _part_text(part: Any) -> str | None:
    """The text of one part of a model's content: a string part, or the text of a block that has any."""
    if isinstance(part, str):
        return part
    if isinstance(part, dict) and part.get("text"):
        return str(part.get("text"))
    return None
