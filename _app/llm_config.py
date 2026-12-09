"""Configuration for the LLM extraction service (§3.D.1).

Extraction is *optional*: the app boots, browses, and hand-enters recipes with
no LLM configured at all. These settings only come into play when one of the
smart importers (§3.D.2–D.4) or the assisted-creation CLI (`_app/assist.py`)
tries to turn raw input into a draft.

Everything is read from the environment so the model is a deployment choice, not
a code change. That same indirection is what lets a future public release point
at a self-hosted / local model (`RCM_LLM_BASE_URL`) or have each user bring their
own key, without touching the importers.

**Two providers, two kinds of auth** (`RCM_LLM_PROVIDER`):

  * ``api`` (the default) — **BYOK**. The Anthropic API with the user's own
    ``sk-ant-`` key. Works anywhere, the hosted deployment included.
  * ``cli`` — **subscription**. Shells out to a logged-in ``claude`` CLI on
    *this machine*, so a Claude subscription pays for the extraction instead of
    API credit.

The split is not a preference, it's a constraint: subscription auth is
interactive and per-user (OAuth credentials in a machine's keychain), so the
hosted app on the cluster cannot borrow one — it has no ``claude`` binary and no
way to log one in. The hosted deployment therefore leaves ``RCM_LLM_PROVIDER``
unset and stays BYOK; the ``cli`` provider is for local tools run by the person
whose subscription it is.

Model defaults: the `claude-api` guidance defaults to Opus, but extraction is a
single-shot structured task that doesn't need it — we deliberately pick the
cheaper tiers (Haiku for text, Sonnet for vision) to keep per-import cost low for
personal use now and at public scale later. Override via env if you want more.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, replace
from enum import Enum

DEFAULT_TEXT_MODEL = "claude-haiku-4-5"
DEFAULT_VISION_MODEL = "claude-sonnet-4-6"

# The CLI takes *aliases* ("haiku", "sonnet", "opus") as well as full model ids,
# and an alias always resolves to the current model in that tier. A pinned id can
# go stale and be rejected outright, so the CLI provider's default is an alias —
# deliberately a different namespace from the API provider's pinned ids above.
DEFAULT_CLI_MODEL = "haiku"
DEFAULT_CLI_BINARY = "claude"
# Generous: a cold CLI start plus a structured extraction measured ~5-10s, and
# the only job of this bound is to stop a wedged subprocess hanging the caller.
DEFAULT_CLI_TIMEOUT = 120.0


class Provider(str, Enum):
    """Which backend does the extracting, and therefore how it's paid for."""

    API = "api"  # BYOK: the Anthropic API with the user's own key
    CLI = "cli"  # subscription: a logged-in `claude` CLI on this machine


@dataclass(frozen=True)
class LLMConfig:
    """Resolved extraction settings. `api_key` is None when unconfigured."""

    api_key: str | None
    base_url: str | None
    text_model: str
    vision_model: str
    provider: Provider = Provider.API
    cli_binary: str = DEFAULT_CLI_BINARY
    cli_model: str = DEFAULT_CLI_MODEL
    cli_timeout: float = DEFAULT_CLI_TIMEOUT

    @property
    def configured(self) -> bool:
        """Whether the **API** path has a key.

        Not a general "is extraction available" test: the CLI path needs no key
        at all, and its readiness is a binary-on-PATH question instead. Use
        `extraction_available()` for the provider-aware answer.
        """
        return bool(self.api_key)


def _parse_provider(raw: str | None) -> Provider:
    """Read `RCM_LLM_PROVIDER`, case- and whitespace-insensitively.

    An unrecognized value falls back to the API provider rather than raising:
    extraction is an optional feature and a typo in one env var must not stop
    the app booting. The capabilities endpoint still reports the truth.
    """
    try:
        return Provider((raw or "").strip().lower() or Provider.API.value)
    except ValueError:
        return Provider.API


def _parse_timeout(raw: str | None) -> float:
    try:
        value = float(raw) if raw else DEFAULT_CLI_TIMEOUT
    except ValueError:
        return DEFAULT_CLI_TIMEOUT
    return value if value > 0 else DEFAULT_CLI_TIMEOUT


def load_llm_config() -> LLMConfig:
    """Read extraction config from the environment.

    `RCM_LLM_API_KEY` takes precedence; `ANTHROPIC_API_KEY` is the conventional
    fallback so an existing Anthropic environment works with no extra setup.
    """
    api_key = os.environ.get("RCM_LLM_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")
    return LLMConfig(
        api_key=api_key or None,
        base_url=os.environ.get("RCM_LLM_BASE_URL") or None,
        text_model=os.environ.get("RCM_LLM_TEXT_MODEL", DEFAULT_TEXT_MODEL),
        vision_model=os.environ.get("RCM_LLM_VISION_MODEL", DEFAULT_VISION_MODEL),
        provider=_parse_provider(os.environ.get("RCM_LLM_PROVIDER")),
        cli_binary=os.environ.get("RCM_LLM_CLI_BINARY", DEFAULT_CLI_BINARY),
        cli_model=os.environ.get("RCM_LLM_CLI_MODEL", DEFAULT_CLI_MODEL),
        cli_timeout=_parse_timeout(os.environ.get("RCM_LLM_CLI_TIMEOUT")),
    )


def cli_available(config: LLMConfig) -> bool:
    """Is the subscription provider's binary on PATH? (Not whether it's logged
    in — that only shows up when it's actually run.)"""
    return shutil.which(config.cli_binary) is not None


def extraction_available(config: LLMConfig | None = None) -> bool:
    """Whether smart import can be offered **with no help from the caller**.
    Importers and the UI gate on this.

    Provider-aware: the API path needs a key, the CLI path needs a binary. A
    caller-supplied BYOK key is deliberately not considered here — the server
    can't know whether a browser is holding one, so `byok_accepted()` reports
    what the server *accepts* and the client combines the two.
    """
    config = config or load_llm_config()
    if config.provider is Provider.CLI:
        return cli_available(config)
    return config.configured


def byok_accepted(config: LLMConfig | None = None) -> bool:
    """Whether this server will use a key the caller supplies per request.

    True only for the API provider. A caller's `sk-ant-` key means nothing to the
    subscription provider, which authenticates as whoever is logged into the
    local `claude` CLI — and handing someone else's credential to a subprocess is
    not a thing we do. So the CLI provider refuses BYOK outright.
    """
    config = config or load_llm_config()
    return config.provider is Provider.API


def with_api_key(config: LLMConfig, api_key: str) -> LLMConfig:
    """`config` with the API key swapped for a caller-supplied one.

    `LLMConfig` is frozen, so this is a copy — the process-wide config is never
    mutated by a request, and two concurrent requests can't see each other's key.
    """
    return replace(config, api_key=api_key)
