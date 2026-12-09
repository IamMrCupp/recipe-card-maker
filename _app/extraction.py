"""LLM extraction service — the shared core for the smart importers (§3.D.1).

One job: turn raw input (pasted text and/or a photo) into a **markdown recipe
draft** in the corpus frontmatter shape, ready to hand to the §C editor as its
`initialMarkdown`. The website (§D.2), photo (§D.3), and social (§D.4) importers
are all thin front-ends to `Extractor.extract`.

Design notes:
  - **Provider-agnostic.** `Extractor` is the seam, and there are two
    implementations behind it, differing only in *how the model is paid for*:
    `ClaudeExtractor` (the Anthropic API with the user's own key — BYOK) and
    `ClaudeCliExtractor` (a logged-in `claude` CLI on this machine — a Claude
    subscription). `RCM_LLM_PROVIDER` picks one; the importers never know which
    they got. A local-model provider would drop in the same way.
  - **Subscription auth is local-only, by necessity.** It lives in a machine's
    keychain and is acquired interactively, so the hosted app can't borrow it —
    see `llm_config`. The CLI provider is for tools run by the person whose
    subscription it is; the server stays on the API provider.
  - **Structured, then rendered.** The model fills a typed `RecipeDraft` via the
    SDK's structured-output `messages.parse`; we then serialize that to markdown
    deterministically (`render_markdown`). Structured output is far more reliable
    than asking for raw markdown, and lets us leave low-confidence fields *blank*
    for the human rather than fabricating them.
  - **Never crashes the app.** A missing key or an unreachable API raises
    `ExtractionUnavailable`; callers turn that into a clean "unavailable, enter by
    hand" — the §C hand-entry path is entirely independent of this module.
"""

from __future__ import annotations

import base64
import json
import subprocess
from dataclasses import dataclass
from typing import Protocol

import anthropic
from pydantic import BaseModel, Field, ValidationError

from _app.byok import redact
from _app.llm_config import LLMConfig, Provider, cli_available, load_llm_config

# Output cap for a single recipe draft — generous for ingredients + method, far
# below any timeout concern.
_MAX_TOKENS = 2048


class ExtractionUnavailable(RuntimeError):
    """No provider configured, or the provider was unreachable. Never a crash."""


@dataclass(frozen=True)
class ImageInput:
    """A photo to extract from. `data` is raw bytes; we base64-encode at call time."""

    data: bytes
    media_type: str  # e.g. "image/jpeg", "image/png"


class RecipeDraft(BaseModel):
    """The structured shape the model fills. Every field is optional — anything
    the model isn't confident about comes back empty for the human to complete.
    Never fabricate quantities or steps that aren't present in the source."""

    title: str | None = None
    category: str | None = None
    cuisine: str | None = None
    tags: list[str] = Field(default_factory=list)
    active_time: str | None = None
    total_time: str | None = None
    yield_amount: str | None = None  # rendered to the `yield:` frontmatter key
    difficulty: str | None = None
    notes: str | None = None
    intro: str | None = None  # one short prose paragraph under the title
    ingredients: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)


class Extractor(Protocol):
    """Raw input -> markdown draft. Implementations raise ExtractionUnavailable
    when they can't reach their backing model."""

    def extract(
        self,
        *,
        text: str | None = None,
        image: ImageInput | None = None,
        source_url: str | None = None,
        source: str | None = None,
    ) -> str: ...


EXTRACTION_PROMPT = """\
You extract a single recipe from the supplied content into a structured draft.

Rules:
- Fill only what is clearly present in the source. If a field is missing or you
  are unsure, leave it empty — do NOT guess or fabricate quantities, times, or steps.
- `ingredients`: one item per entry, kept close to the source wording
  (e.g. "200 g all-purpose flour").
- `steps`: the method as an ordered list, one step per entry.
- `intro`: at most one or two sentences of context if the source offers it; else empty.
- `tags`: a few lowercase keywords if obvious; else empty.
- If the content is not a recipe, return an essentially empty draft rather than
  inventing one.
"""


class ClaudeExtractor:
    """`Extractor` backed by the Anthropic API (structured output + vision)."""

    def __init__(self, config: LLMConfig, client: anthropic.Anthropic | None = None) -> None:
        self._config = config
        # The client is injectable so tests run against a recorded response and
        # never touch the network.
        self._client = client or _make_client(config)

    def extract(
        self,
        *,
        text: str | None = None,
        image: ImageInput | None = None,
        source_url: str | None = None,
        source: str | None = None,
    ) -> str:
        if text is None and image is None:
            raise ValueError("extract() requires text or image")

        content: list[dict] = [{"type": "text", "text": EXTRACTION_PROMPT}]
        if image is not None:
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": image.media_type,
                        "data": base64.standard_b64encode(image.data).decode("ascii"),
                    },
                }
            )
        if text is not None:
            content.append({"type": "text", "text": text})

        # A photo is the dominant signal when present, so it drives model choice.
        model = self._config.vision_model if image is not None else self._config.text_model

        try:
            resp = self._client.messages.parse(
                model=model,
                max_tokens=_MAX_TOKENS,
                messages=[{"role": "user", "content": content}],
                output_format=RecipeDraft,
            )
        except anthropic.APIError as exc:  # connection / timeout / auth / status
            # The SDK may quote the failed request, and this message becomes a
            # 503 body. With BYOK the key in `config` belongs to the caller —
            # redact before it can reach a response or a log line.
            detail = redact(exc, self._config.api_key)
            raise ExtractionUnavailable(f"extraction failed: {detail}") from exc

        draft = resp.parsed_output
        if draft is None:
            raise ExtractionUnavailable("model returned no structured output")
        return render_markdown(draft, source_url=source_url, source=source)


def draft_json_schema() -> dict:
    """The `RecipeDraft` shape as a JSON Schema, for providers that take one.

    Derived from the model rather than hand-written, so the two providers can
    never drift apart on what a draft is. Pydantic's dialect (``anyOf`` optional
    unions, ``default``/``title`` keys) goes into the CLI's ``--json-schema``
    verbatim — verified against claude 2.1.332.
    """
    return RecipeDraft.model_json_schema()


@dataclass(frozen=True)
class CliResult:
    """What running the CLI produced. Mirrors the bit of `CompletedProcess` we use."""

    returncode: int
    stdout: str
    stderr: str


class CliRunner(Protocol):
    """Runs the CLI. Injected in tests so nothing shells out and CI stays offline."""

    def __call__(self, argv: list[str], *, timeout: float) -> CliResult: ...


def _run_cli(argv: list[str], *, timeout: float) -> CliResult:
    """Default `CliRunner`: run the binary and capture its output.

    `stdin` is closed deliberately. In print mode the CLI reads piped input if
    there is any and waits a few seconds for it otherwise, so handing it a
    closed stdin is what keeps a non-interactive extraction from stalling.
    """
    # argv is assembled in `_argv`, never from user input.
    proc = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    return CliResult(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


def _stderr_tail(stderr: str, limit: int = 300) -> str:
    """Last of the CLI's stderr, for an error message a human can act on."""
    text = " ".join(stderr.split())
    return text[-limit:] if text else "(no stderr)"


class ClaudeCliExtractor:
    """`Extractor` backed by a logged-in `claude` CLI — the **subscription** path.

    The CLI is driven in print mode with a JSON-Schema contract, which is the
    structured-output equivalent of the API provider's `messages.parse`: the
    reply is validated straight back into `RecipeDraft`, and the shared
    `render_markdown` turns it into corpus markdown. Identical output shape to
    the API provider; only the billing and the transport differ.

    Text only. The API provider sends a photo as a base64 image block, but print
    mode has no image input, so a photo here degrades to `ExtractionUnavailable`
    rather than silently extracting from the prompt alone.
    """

    def __init__(self, config: LLMConfig, runner: CliRunner | None = None) -> None:
        self._config = config
        self._runner = runner or _run_cli

    def _argv(self, text: str) -> list[str]:
        """Build the CLI invocation.

        The two safety flags are load-bearing and pinned by a test: this is an
        extraction, so it has no business touching files, running commands, or
        loading whoever's MCP servers happen to be configured on the machine.
        """
        return [
            self._config.cli_binary,
            "-p",
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(draft_json_schema()),
            "--model",
            self._config.cli_model,
            "--allowedTools",
            "",
            "--strict-mcp-config",
            "--system-prompt",
            EXTRACTION_PROMPT,
            text,
        ]

    def extract(
        self,
        *,
        text: str | None = None,
        image: ImageInput | None = None,
        source_url: str | None = None,
        source: str | None = None,
    ) -> str:
        if text is None and image is None:
            raise ValueError("extract() requires text or image")
        if image is not None:
            raise ExtractionUnavailable(
                "the subscription (CLI) provider can't read photos — photo import needs "
                "the API provider (RCM_LLM_PROVIDER=api with a key)"
            )

        binary = self._config.cli_binary
        try:
            result = self._runner(self._argv(text or ""), timeout=self._config.cli_timeout)
        except FileNotFoundError as exc:
            raise ExtractionUnavailable(f"`{binary}` isn't on PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise ExtractionUnavailable(
                f"`{binary}` timed out after {self._config.cli_timeout:g}s"
            ) from exc
        except OSError as exc:  # couldn't spawn it at all
            raise ExtractionUnavailable(f"couldn't run `{binary}`: {exc}") from exc

        if result.returncode != 0:
            raise ExtractionUnavailable(
                f"`{binary}` exited {result.returncode}: {_stderr_tail(result.stderr)}"
            )

        try:
            envelope = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise ExtractionUnavailable(f"`{binary}` returned no JSON envelope") from exc
        if not isinstance(envelope, dict):
            raise ExtractionUnavailable(f"`{binary}` returned an unexpected envelope")
        if envelope.get("is_error"):
            raise ExtractionUnavailable(
                f"`{binary}` reported an error: {envelope.get('subtype') or 'unknown'}"
            )

        # `result` holds the model's JSON as a *string* — the CLI validates it
        # against the schema, but it still has to be parsed on this side.
        raw = envelope.get("result")
        if not isinstance(raw, str) or not raw.strip():
            raise ExtractionUnavailable(f"`{binary}` returned no structured output")
        try:
            draft = RecipeDraft.model_validate_json(raw)
        except ValidationError as exc:
            raise ExtractionUnavailable(
                f"`{binary}` output didn't match the draft schema: {exc}"
            ) from exc

        return render_markdown(draft, source_url=source_url, source=source)


def _make_client(config: LLMConfig) -> anthropic.Anthropic:
    kwargs: dict = {"api_key": config.api_key}
    if config.base_url:
        kwargs["base_url"] = config.base_url
    return anthropic.Anthropic(**kwargs)


def get_extractor(
    config: LLMConfig | None = None,
    client: anthropic.Anthropic | None = None,
    runner: CliRunner | None = None,
) -> Extractor:
    """Return the configured extractor, or raise ExtractionUnavailable if the
    selected provider isn't usable. The single entry point the importers call.

    `client` (API) and `runner` (CLI) are the per-provider test seams; passing a
    runner also skips the PATH check, since a stubbed runner needs no binary.
    """
    config = config or load_llm_config()
    if config.provider is Provider.CLI:
        if runner is None and not cli_available(config):
            raise ExtractionUnavailable(
                f"`{config.cli_binary}` isn't on PATH — subscription extraction needs a "
                "logged-in Claude Code install on this machine"
            )
        return ClaudeCliExtractor(config, runner=runner)
    if not config.configured:
        raise ExtractionUnavailable("LLM extraction is not configured (no API key)")
    return ClaudeExtractor(config, client=client)


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------

# Full frontmatter key set, in corpus order (matches cakes/erdbeertorte.md and the
# hand-entry STARTER in _web/src/routes/new/+page.svelte). Keys the model doesn't
# fill — source/source_url (the importer sets provenance) and the user-only
# last_made/rating — render blank so the editor presents the complete template.
_FRONTMATTER_KEYS = (
    "title",
    "category",
    "cuisine",
    "source",
    "source_url",
    "tags",
    "active_time",
    "total_time",
    "yield",
    "difficulty",
    "last_made",
    "rating",
    "notes",
)


def _scalar(value: str | None) -> str:
    """Render a scalar frontmatter value for the minimal YAML-ish parser
    (_tools/recipe_parser._parse_frontmatter). The parser splits each line on its
    *first* colon, so a colon inside a value (e.g. a URL) round-trips fine and
    needs no quoting. The one genuine ambiguity is a leading '[', which would be
    read as an inline list — quote that."""
    if not value:
        return ""
    text = value.strip()
    if text.startswith("["):
        escaped = text.replace('"', '\\"')
        return f'"{escaped}"'
    return text


def render_markdown(
    draft: RecipeDraft,
    *,
    source_url: str | None = None,
    source: str | None = None,
) -> str:
    """Serialize a `RecipeDraft` into corpus-shaped recipe markdown.

    Deterministic and side-effect free — the unit-test anchor for the whole
    service. Empty fields render as blank lines/keys for the human to fill.
    `source`/`source_url` are the importer's provenance, blank for hand entry.
    """
    values: dict[str, str] = {
        "title": _scalar(draft.title),
        "category": _scalar(draft.category),
        "cuisine": _scalar(draft.cuisine),
        "source": _scalar(source),
        "source_url": _scalar(source_url),
        "tags": "[" + ", ".join(draft.tags) + "]",
        "active_time": _scalar(draft.active_time),
        "total_time": _scalar(draft.total_time),
        "yield": _scalar(draft.yield_amount),
        "difficulty": _scalar(draft.difficulty),
        "last_made": "",
        "rating": "",
        "notes": _scalar(draft.notes),
    }

    lines: list[str] = ["---"]
    lines += [f"{key}: {values[key]}".rstrip() for key in _FRONTMATTER_KEYS]
    lines.append("---")

    title = (draft.title or "").strip()
    lines += ["", f"# {title}".rstrip()]

    if draft.intro and draft.intro.strip():
        lines += ["", draft.intro.strip()]

    lines += ["", "## Yield and timing", ""]
    lines.append(f"- {draft.yield_amount.strip()}" if draft.yield_amount else "-")

    lines += ["", "## Ingredients", ""]
    lines += [f"- {item.strip()}" for item in draft.ingredients] or ["-"]

    lines += ["", "## Method", ""]
    lines += [f"{i}. {step.strip()}" for i, step in enumerate(draft.steps, 1)] or ["1."]

    return "\n".join(lines) + "\n"
