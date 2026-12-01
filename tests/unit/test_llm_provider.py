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


def test_vertex_reads_only_vertex_project(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_module(monkeypatch, "langchain_google_vertexai", "ChatVertexAI")
    monkeypatch.delenv("VERTEX_PROJECT", raising=False)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "other-project")

    with pytest.raises(ValueError, match="VERTEX_PROJECT"):
        build_chat_model(provider="vertex", model_name="m", temperature=0.0)


def test_missing_model_takes_the_provider_default_not_an_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("DEEPSEEK_MODEL", "VERTEX_GENERATION_MODEL", "VERTEX_MODEL", "GEMINI_MODEL"):
        monkeypatch.setenv(name, "from-env")
    defaults = provider_default_models()

    assert resolve_model_config(provider="deepseek", model_name=None) == ModelConfig("deepseek", defaults["deepseek"])
    assert resolve_model_config(provider="vertex", model_name="") == ModelConfig("vertex", defaults["vertex"])
    assert resolve_model_config(provider="gemini_api", model_name=None) == ModelConfig("gemini_api",
                                                                                       defaults["gemini_api"])


@pytest.mark.parametrize(("provider", "module", "attr"), [
    ("deepseek", "langchain_openai", "ChatOpenAI"),
    ("vertex", "langchain_google_vertexai", "ChatVertexAI"),
    ("gemini_api", "langchain_google_genai", "ChatGoogleGenerativeAI"),
])
def test_temperature_none_is_not_sent(monkeypatch: pytest.MonkeyPatch, provider, module, attr) -> None:
    _install_fake_module(monkeypatch, module, attr)
    for name in ("DEEPSEEK_API_KEY", "VERTEX_PROJECT", "GEMINI_API_KEY"):
        monkeypatch.setenv(name, "x")

    assert "temperature" not in build_chat_model(provider=provider, model_name="m", temperature=None).kwargs
