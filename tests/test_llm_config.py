"""Tests for extraction configuration — in particular provider selection.

The provider decides *how the model is paid for*: an API key (BYOK) or a
logged-in `claude` CLI (a Claude subscription). Getting that wrong silently is
the failure worth guarding: an app that thinks it has extraction when it doesn't,
or that reports the API path's readiness for the CLI path.
"""

from __future__ import annotations

import pytest

from _app.llm_config import (
    DEFAULT_CLI_MODEL,
    DEFAULT_CLI_TIMEOUT,
    DEFAULT_TEXT_MODEL,
    LLMConfig,
    Provider,
    extraction_available,
    load_llm_config,
)

ENV_VARS = (
    "RCM_LLM_PROVIDER",
    "RCM_LLM_API_KEY",
    "ANTHROPIC_API_KEY",
    "RCM_LLM_BASE_URL",
    "RCM_LLM_TEXT_MODEL",
    "RCM_LLM_VISION_MODEL",
    "RCM_LLM_CLI_BINARY",
    "RCM_LLM_CLI_MODEL",
    "RCM_LLM_CLI_TIMEOUT",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Start every test from an unconfigured environment."""
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


# --- defaults --------------------------------------------------------------


def test_defaults_to_the_api_provider_and_no_key():
    config = load_llm_config()

    assert config.provider is Provider.API
    assert config.api_key is None
    assert config.configured is False
    assert config.text_model == DEFAULT_TEXT_MODEL
    assert config.cli_model == DEFAULT_CLI_MODEL
    assert config.cli_timeout == DEFAULT_CLI_TIMEOUT


def test_the_api_key_falls_back_to_the_conventional_env_var(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-conventional")
    assert load_llm_config().api_key == "sk-conventional"

    monkeypatch.setenv("RCM_LLM_API_KEY", "sk-explicit")
    assert load_llm_config().api_key == "sk-explicit"  # ours wins


# --- provider parsing ------------------------------------------------------


@pytest.mark.parametrize("raw", ["cli", "CLI", " cli ", "Cli", "CLI "])
def test_the_cli_provider_is_selected_case_insensitively(monkeypatch, raw):
    monkeypatch.setenv("RCM_LLM_PROVIDER", raw)
    assert load_llm_config().provider is Provider.CLI


@pytest.mark.parametrize("raw", ["", "   ", "subscription", "openai", "claude-cli"])
def test_an_unrecognized_provider_falls_back_to_api_rather_than_crashing(monkeypatch, raw):
    """Extraction is optional. A typo in one env var must not stop the app
    booting — `extraction_available()` still reports the truth."""
    monkeypatch.setenv("RCM_LLM_PROVIDER", raw)
    config = load_llm_config()

    assert config.provider is Provider.API


def test_cli_binary_model_and_timeout_are_overridable(monkeypatch):
    monkeypatch.setenv("RCM_LLM_PROVIDER", "cli")
    monkeypatch.setenv("RCM_LLM_CLI_BINARY", "/opt/bin/claude")
    monkeypatch.setenv("RCM_LLM_CLI_MODEL", "sonnet")
    monkeypatch.setenv("RCM_LLM_CLI_TIMEOUT", "45")
    config = load_llm_config()

    assert (config.cli_binary, config.cli_model, config.cli_timeout) == (
        "/opt/bin/claude",
        "sonnet",
        45.0,
    )


@pytest.mark.parametrize("raw", ["not-a-number", "0", "-5", ""])
def test_a_nonsense_timeout_falls_back_to_the_default(monkeypatch, raw):
    """A zero or negative timeout would make every extraction fail instantly."""
    monkeypatch.setenv("RCM_LLM_CLI_TIMEOUT", raw)
    assert load_llm_config().cli_timeout == DEFAULT_CLI_TIMEOUT


# --- availability is provider-aware ---------------------------------------


def test_the_api_path_is_available_only_with_a_key(monkeypatch):
    assert extraction_available() is False

    monkeypatch.setenv("RCM_LLM_API_KEY", "sk-test")
    assert extraction_available() is True


def test_the_cli_path_is_available_on_a_binary_not_a_key(monkeypatch):
    """The subscription path has no key by design, so keying availability off
    `configured` would report it as unavailable forever."""
    monkeypatch.setenv("RCM_LLM_PROVIDER", "cli")
    monkeypatch.setattr("_app.llm_config.shutil.which", lambda _name: "/usr/local/bin/claude")

    assert load_llm_config().configured is False
    assert extraction_available() is True


def test_the_cli_path_is_unavailable_without_the_binary(monkeypatch):
    monkeypatch.setenv("RCM_LLM_PROVIDER", "cli")
    monkeypatch.setenv("RCM_LLM_API_KEY", "sk-test")  # a key doesn't help the CLI path
    monkeypatch.setattr("_app.llm_config.shutil.which", lambda _name: None)

    assert extraction_available() is False


def test_configured_describes_the_api_key_only():
    """Documented narrowly on purpose — see `extraction_available`."""
    assert LLMConfig(api_key="sk", base_url=None, text_model="t", vision_model="v").configured
    assert not LLMConfig(
        api_key=None, base_url=None, text_model="t", vision_model="v", provider=Provider.CLI
    ).configured
