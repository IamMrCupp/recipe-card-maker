"""Tests for the subscription (CLI) extraction provider.

No subprocess and no network: a fake `CliRunner` returns a recorded `claude -p`
envelope, so what's under test is the contract with the CLI — the argv we build,
the envelope we parse, and every way it can go wrong — not model accuracy. CI
needs neither a `claude` binary nor an API key.
"""

from __future__ import annotations

import json
import subprocess

import pytest
from recipe_parser import parse_recipe_text

from _app.extraction import (
    ClaudeCliExtractor,
    ClaudeExtractor,
    CliResult,
    ExtractionUnavailable,
    ImageInput,
    RecipeDraft,
    draft_json_schema,
    get_extractor,
)
from _app.llm_config import LLMConfig, Provider
from _app.social_import import import_social
from _app.web_import import ImportUnavailable

CLI_CONFIG = LLMConfig(
    api_key=None,  # the whole point: the subscription path needs no key
    base_url=None,
    text_model="claude-haiku-4-5",
    vision_model="claude-sonnet-4-6",
    provider=Provider.CLI,
    cli_binary="claude",
    cli_model="haiku",
    cli_timeout=30.0,
)

API_CONFIG = LLMConfig(
    api_key="sk-test",
    base_url=None,
    text_model="claude-haiku-4-5",
    vision_model="claude-sonnet-4-6",
)

DRAFT_JSON = json.dumps(
    {
        "title": "Plum Galette",
        "tags": ["plum", "tart"],
        "active_time": "30m",
        "total_time": "1h20m",
        "yield_amount": "Serves 8",
        "intro": "A rustic free-form tart.",
        "ingredients": ["190 g plain flour", "700 g ripe plums"],
        "steps": ["Chill the pastry.", "Bake at 200C for 40 minutes."],
    }
)


def envelope(result: str = DRAFT_JSON, **overrides) -> str:
    """A `claude -p --output-format json` envelope, trimmed to what we read."""
    body = {"type": "result", "subtype": "success", "is_error": False, "result": result}
    body.update(overrides)
    return json.dumps(body)


class FakeRunner:
    """Stands in for running the CLI. Records argv so we can assert on it."""

    def __init__(self, result: CliResult | None = None, error: Exception | None = None):
        self._result = result or CliResult(returncode=0, stdout=envelope(), stderr="")
        self._error = error
        self.argv: list[str] | None = None
        self.timeout: float | None = None
        self.calls = 0

    def __call__(self, argv: list[str], *, timeout: float) -> CliResult:
        self.argv = argv
        self.timeout = timeout
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._result


# --- the happy path --------------------------------------------------------


def test_extracts_corpus_markdown_from_a_cli_envelope():
    runner = FakeRunner()
    markdown = ClaudeCliExtractor(CLI_CONFIG, runner=runner).extract(
        text="plum galette recipe", source_url="https://example.com/galette", source="assisted"
    )

    assert runner.calls == 1
    assert markdown.startswith("---\n")
    assert "title: Plum Galette" in markdown
    assert "source: assisted" in markdown
    assert "source_url: https://example.com/galette" in markdown
    assert "- 190 g plain flour" in markdown
    assert "1. Chill the pastry." in markdown


def test_the_draft_round_trips_through_the_real_parser():
    """A draft is only useful if it's valid corpus markdown."""
    markdown = ClaudeCliExtractor(CLI_CONFIG, runner=FakeRunner()).extract(text="x")
    recipe = parse_recipe_text(markdown)

    assert recipe.title == "Plum Galette"
    assert recipe.slug == "plum_galette"
    assert [s.name for s in recipe.sections] == ["Yield and timing", "Ingredients", "Method"]


def test_both_providers_render_the_same_markdown_for_the_same_draft():
    """The provider is a billing choice, not an output difference."""
    from types import SimpleNamespace

    draft = RecipeDraft.model_validate_json(DRAFT_JSON)

    class FakeMessages:
        def parse(self, **_kwargs):
            return SimpleNamespace(parsed_output=draft)

    api_markdown = ClaudeExtractor(
        API_CONFIG, client=SimpleNamespace(messages=FakeMessages())
    ).extract(text="x", source="assisted")
    cli_markdown = ClaudeCliExtractor(CLI_CONFIG, runner=FakeRunner()).extract(
        text="x", source="assisted"
    )

    assert cli_markdown == api_markdown


# --- the argv contract (these are the safety rails) ------------------------


def test_argv_pins_the_print_mode_and_schema_contract():
    runner = FakeRunner()
    ClaudeCliExtractor(CLI_CONFIG, runner=runner).extract(text="plum galette")
    argv = runner.argv

    assert argv[0] == "claude"
    assert "-p" in argv
    assert argv[argv.index("--output-format") + 1] == "json"
    assert argv[argv.index("--model") + 1] == "haiku"  # the CLI alias, not the API's id
    assert json.loads(argv[argv.index("--json-schema") + 1]) == draft_json_schema()
    assert argv[-1] == "plum galette"  # the content is the prompt, last
    assert runner.timeout == 30.0


def test_argv_denies_tools_and_the_machines_mcp_servers():
    """An extraction has no business touching files, shells, or MCP servers. If a
    future CLI renames these flags this test fails rather than the provider
    quietly running with tools enabled."""
    runner = FakeRunner()
    ClaudeCliExtractor(CLI_CONFIG, runner=runner).extract(text="x")
    argv = runner.argv

    assert argv[argv.index("--allowedTools") + 1] == ""
    assert "--strict-mcp-config" in argv


def test_the_schema_is_derived_from_the_shared_draft_model():
    """One source of truth for the draft shape across both providers."""
    assert draft_json_schema() == RecipeDraft.model_json_schema()
    assert set(draft_json_schema()["properties"]) == set(RecipeDraft.model_fields)


def test_a_custom_binary_is_honored():
    config = LLMConfig(
        api_key=None,
        base_url=None,
        text_model="t",
        vision_model="v",
        provider=Provider.CLI,
        cli_binary="/opt/bin/claude",
    )
    runner = FakeRunner()
    ClaudeCliExtractor(config, runner=runner).extract(text="x")

    assert runner.argv[0] == "/opt/bin/claude"


# --- every way it can fail ------------------------------------------------


def test_a_nonzero_exit_is_unavailable_and_quotes_stderr():
    runner = FakeRunner(CliResult(returncode=1, stdout="", stderr="Invalid API key\n"))
    with pytest.raises(ExtractionUnavailable, match="exited 1.*Invalid API key"):
        ClaudeCliExtractor(CLI_CONFIG, runner=runner).extract(text="x")


def test_an_error_envelope_is_unavailable():
    runner = FakeRunner(
        CliResult(
            returncode=0,
            stdout=envelope(
                result="Reached maximum turns", is_error=True, subtype="error_max_turns"
            ),
            stderr="",
        )
    )
    with pytest.raises(ExtractionUnavailable, match="error_max_turns"):
        ClaudeCliExtractor(CLI_CONFIG, runner=runner).extract(text="x")


def test_non_json_stdout_is_unavailable():
    runner = FakeRunner(CliResult(returncode=0, stdout="Welcome to Claude Code!", stderr=""))
    with pytest.raises(ExtractionUnavailable, match="no JSON envelope"):
        ClaudeCliExtractor(CLI_CONFIG, runner=runner).extract(text="x")


def test_a_non_object_envelope_is_unavailable():
    runner = FakeRunner(CliResult(returncode=0, stdout="[1, 2, 3]", stderr=""))
    with pytest.raises(ExtractionUnavailable, match="unexpected envelope"):
        ClaudeCliExtractor(CLI_CONFIG, runner=runner).extract(text="x")


@pytest.mark.parametrize("result", ["", "   ", None, 42])
def test_a_missing_result_field_is_unavailable(result):
    runner = FakeRunner(CliResult(returncode=0, stdout=envelope(result=result), stderr=""))
    with pytest.raises(ExtractionUnavailable, match="no structured output"):
        ClaudeCliExtractor(CLI_CONFIG, runner=runner).extract(text="x")


def test_output_that_isnt_a_draft_is_unavailable_not_a_crash():
    runner = FakeRunner(
        CliResult(returncode=0, stdout=envelope(result='{"ingredients": "not a list"}'), stderr="")
    )
    with pytest.raises(ExtractionUnavailable, match="didn't match the draft schema"):
        ClaudeCliExtractor(CLI_CONFIG, runner=runner).extract(text="x")


def test_a_missing_binary_is_unavailable():
    runner = FakeRunner(error=FileNotFoundError("claude"))
    with pytest.raises(ExtractionUnavailable, match="isn't on PATH"):
        ClaudeCliExtractor(CLI_CONFIG, runner=runner).extract(text="x")


def test_a_timeout_is_unavailable_and_names_the_bound():
    runner = FakeRunner(error=subprocess.TimeoutExpired(cmd="claude", timeout=30.0))
    with pytest.raises(ExtractionUnavailable, match="timed out after 30s"):
        ClaudeCliExtractor(CLI_CONFIG, runner=runner).extract(text="x")


def test_an_unspawnable_binary_is_unavailable():
    runner = FakeRunner(error=PermissionError("denied"))
    with pytest.raises(ExtractionUnavailable, match="couldn't run"):
        ClaudeCliExtractor(CLI_CONFIG, runner=runner).extract(text="x")


# --- the documented gap: no vision on the subscription path ---------------


def test_a_photo_degrades_rather_than_extracting_from_the_prompt_alone():
    """Print mode has no image input. Failing loudly beats returning a draft
    invented from nothing but the system prompt."""
    runner = FakeRunner()
    with pytest.raises(ExtractionUnavailable, match="can't read photos"):
        ClaudeCliExtractor(CLI_CONFIG, runner=runner).extract(
            image=ImageInput(data=b"\xff\xd8\xff", media_type="image/jpeg")
        )
    assert runner.calls == 0  # and it never spent a turn finding out


def test_no_input_at_all_is_a_programming_error():
    with pytest.raises(ValueError, match="requires text or image"):
        ClaudeCliExtractor(CLI_CONFIG, runner=FakeRunner()).extract()


# --- provider selection ---------------------------------------------------


def test_get_extractor_returns_the_cli_provider_when_selected():
    extractor = get_extractor(CLI_CONFIG, runner=FakeRunner())
    assert isinstance(extractor, ClaudeCliExtractor)


def test_get_extractor_returns_the_api_provider_by_default():
    assert isinstance(get_extractor(API_CONFIG), ClaudeExtractor)


def test_the_cli_provider_needs_no_api_key():
    """Regression guard: the API path's `configured` check must not gate the
    subscription path, which has no key by design."""
    assert CLI_CONFIG.configured is False
    assert isinstance(get_extractor(CLI_CONFIG, runner=FakeRunner()), ClaudeCliExtractor)


def test_a_missing_binary_is_reported_at_selection_time(monkeypatch):
    monkeypatch.setattr("_app.extraction.cli_available", lambda _config: False)
    with pytest.raises(ExtractionUnavailable, match="logged-in Claude Code install"):
        get_extractor(CLI_CONFIG)


def test_an_importer_takes_the_cli_provider_unchanged():
    """The `Extractor` seam is why adding a provider needed no importer edits."""
    runner = FakeRunner()
    markdown = import_social(
        "plum galette recipe",
        extractor_factory=lambda: ClaudeCliExtractor(CLI_CONFIG, runner=runner),
    )

    assert "title: Plum Galette" in markdown
    assert "source: social" in markdown  # the importer's provenance, not the provider's
    assert runner.calls == 1


def test_an_importer_still_degrades_when_the_cli_is_unavailable():
    runner = FakeRunner(error=FileNotFoundError("claude"))
    with pytest.raises(ImportUnavailable, match="enter it by hand"):
        import_social(
            "text", extractor_factory=lambda: ClaudeCliExtractor(CLI_CONFIG, runner=runner)
        )
