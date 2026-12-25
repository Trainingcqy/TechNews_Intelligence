"""Chat-model factory shared by the agent, the ingest pipeline and the evaluation scripts."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from common.model_settings import provider_default_models

DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"


@dataclass(frozen=True)
class ModelConfig:
    provider: str
    model: str


def _clean(value: Any) -> str:
    return str(value or "").strip()


def normalize_provider(provider: str | None) -> str:
    normalized = _clean(provider).lower()
    providers = provider_default_models()
    if normalized not in providers:
        raise ValueError(f"Unsupported provider: {provider}. Expected one of: {'|'.join(providers)}.")
    return normalized


def resolve_model_config(*, provider: str | None, model_name: str | None) -> ModelConfig:
    normalized = normalize_provider(provider)
    return ModelConfig(provider=normalized, model=_clean(model_name) or provider_default_models()[normalized])


def _deepseek_timeout() -> float:
    raw = _clean(os.getenv("DEEPSEEK_TIMEOUT_SEC", "120"))
    try:
        return max(5.0, min(float(raw), 600.0))
    except Exception:
        return 120.0


def build_chat_model(*, provider: str | None, model_name: str | None, temperature: float | None) -> Any:
    """Create a LangChain chat model for the requested provider. A temperature of None is not sent."""
    config = resolve_model_config(provider=provider, model_name=model_name)
    options = {} if temperature is None else {"temperature": float(temperature)}

    api_key = _clean(os.getenv("DEEPSEEK_API_KEY", ""))
    if not api_key:
        raise ValueError("DEEPSEEK_API_KEY is required for provider=deepseek.")
    base_url = (_clean(os.getenv("DEEPSEEK_BASE_URL", "")) or DEFAULT_DEEPSEEK_BASE_URL).rstrip("/")
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(model=config.model, api_key=api_key, base_url=base_url, timeout=_deepseek_timeout(), **options)
