from __future__ import annotations

import sys
import types

import pytest

from common.llm_provider import (
    ModelConfig,
    build_chat_model,
    resolve_model_config,
)
from common.model_settings import provider_default_models


class _FakeChatModel:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


def _install_fake_module(monkeypatch: pytest.MonkeyPatch, name: str, attr: str) -> None:
    module = types.ModuleType(name)
    setattr(module, attr, _FakeChatModel)
    monkeypatch.setitem(sys.modules, name, module)


def test_missing_model_takes_the_provider_default_not_an_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_MODEL", "from-env")
    defaults = provider_default_models()

    assert resolve_model_config(provider="deepseek", model_name=None) == ModelConfig("deepseek", defaults["deepseek"])
    assert resolve_model_config(provider="deepseek", model_name="") == ModelConfig("deepseek", defaults["deepseek"])


def test_temperature_none_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_module(monkeypatch, "langchain_openai", "ChatOpenAI")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "x")

    assert "temperature" not in build_chat_model(provider="deepseek", model_name="m", temperature=None).kwargs
