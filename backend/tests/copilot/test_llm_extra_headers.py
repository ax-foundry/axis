"""The copilot's OpenAI-compatible clients send the configured extra headers."""

import pytest

from app.copilot.llm import provider as provider_module
from app.copilot.llm.provider import LLMProvider, LLMProviderType, llm_extra_headers


def _set_headers(monkeypatch, raw: str | None) -> None:
    from axion._core.environment import settings as axion_settings

    monkeypatch.setattr(axion_settings, "llm_extra_headers", raw)


def _set_openai(monkeypatch) -> None:
    monkeypatch.setattr(provider_module.settings, "openai_api_key", "test-key")
    monkeypatch.setattr(provider_module.settings, "gateway_api_key", None)
    monkeypatch.setattr(provider_module.settings, "openai_api_base", "https://proxy.example/v1")


def test_no_setting_means_no_headers(monkeypatch) -> None:
    _set_headers(monkeypatch, None)
    assert llm_extra_headers() == {}


def test_setting_is_parsed_one_header_per_line(monkeypatch) -> None:
    _set_headers(monkeypatch, "x-team: evals\nx-tags: a:1,b:2")
    assert llm_extra_headers() == {"x-team": "evals", "x-tags": "a:1,b:2"}


def test_malformed_setting_raises(monkeypatch) -> None:
    _set_headers(monkeypatch, "no-colon-here")
    with pytest.raises(ValueError):
        llm_extra_headers()


def test_pydantic_ai_openai_client_sends_the_headers(monkeypatch) -> None:
    _set_openai(monkeypatch)
    _set_headers(monkeypatch, "x-tags: a:1,b:2")

    model = LLMProvider(provider=LLMProviderType.OPENAI)._get_model()

    assert model.client.default_headers["x-tags"] == "a:1,b:2"
    assert str(model.client.base_url).startswith("https://proxy.example/v1")


def test_pydantic_ai_openai_client_without_setting_keeps_base_url(monkeypatch) -> None:
    _set_openai(monkeypatch)
    _set_headers(monkeypatch, None)

    model = LLMProvider(provider=LLMProviderType.OPENAI)._get_model()

    assert "x-tags" not in model.client.default_headers
    assert str(model.client.base_url).startswith("https://proxy.example/v1")


def test_openai_agents_default_client_sends_the_headers(monkeypatch) -> None:
    import agents

    from app.copilot.oai_agent import OAICopilotAgent

    _set_openai(monkeypatch)
    _set_headers(monkeypatch, "x-tags: a:1,b:2")
    captured = {}
    monkeypatch.setattr(
        agents,
        "set_default_openai_client",
        lambda client, use_for_tracing=True: captured.update(client=client),
    )

    OAICopilotAgent()._get_agent()

    assert captured["client"].default_headers["x-tags"] == "a:1,b:2"
