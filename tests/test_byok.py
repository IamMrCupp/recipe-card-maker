"""BYOK credential handling (issue #52): key-shape validation, redaction, and the
provider-aware config helpers.

The guarantee these tests exist to protect: a key the caller supplies is used for
one request and never surfaces anywhere — not in a message, not in a config shared
with another request. No real key appears in this file; `FAKE_KEY` is obviously
fake and only long enough to pass the shape check.
"""

from __future__ import annotations

import anthropic
import httpx
import pytest

from _app.byok import (
    HEADER_NAME,
    KEY_PREFIX,
    MIN_KEY_LENGTH,
    REDACTED,
    InvalidKey,
    redact,
    validate_key_shape,
)
from _app.extraction import ClaudeExtractor, ExtractionUnavailable
from _app.llm_config import (
    LLMConfig,
    Provider,
    byok_accepted,
    extraction_available,
    with_api_key,
)

FAKE_KEY = "sk-ant-api03-0000000000000000TEST"

API_CONFIG = LLMConfig(
    api_key=None,
    base_url=None,
    text_model="claude-haiku-4-5",
    vision_model="claude-sonnet-4-6",
    provider=Provider.API,
)
CLI_CONFIG = LLMConfig(
    api_key=None,
    base_url=None,
    text_model="claude-haiku-4-5",
    vision_model="claude-sonnet-4-6",
    provider=Provider.CLI,
)


# --- shape validation -------------------------------------------------------


def test_a_plausible_key_passes_and_comes_back_clean():
    assert validate_key_shape(f"  {FAKE_KEY}\n") == FAKE_KEY


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "hunter2",  # a password
        "sk-ant-123",  # truncated
        f"export ANTHROPIC_API_KEY={FAKE_KEY}",  # a whole shell line
        f"sk-ant-api03 {'0' * 30}",  # interior whitespace
        f"Bearer {FAKE_KEY}",  # the header value, not the key
    ],
)
def test_the_usual_paste_mistakes_are_rejected(bad):
    with pytest.raises(InvalidKey):
        validate_key_shape(bad)


def test_the_rejection_never_quotes_the_value_it_rejected():
    """A validation error can end up in a response body and a log line; the thing
    being validated is a credential."""
    almost = f"{KEY_PREFIX}short"
    with pytest.raises(InvalidKey) as exc:
        validate_key_shape(almost)
    assert "short" not in str(exc.value)
    assert almost not in str(exc.value)


def test_header_name_is_a_header_not_a_query_parameter():
    # A query parameter would land the key in access logs and browser history.
    assert HEADER_NAME == "X-Anthropic-Api-Key"


# --- redaction --------------------------------------------------------------


def test_redact_masks_the_key_wherever_it_appears():
    text = f"auth failed for {FAKE_KEY} (x-api-key: {FAKE_KEY})"
    out = redact(text, FAKE_KEY)
    assert FAKE_KEY not in out
    assert out.count(REDACTED) == 2
    assert "auth failed" in out  # the useful part survives


def test_redact_handles_several_keys_and_ignores_missing_ones():
    other = "sk-ant-api03-1111111111111111ELSE"
    out = redact(f"{FAKE_KEY} and {other}", FAKE_KEY, other, None)
    assert FAKE_KEY not in out and other not in out


def test_redact_leaves_a_message_alone_when_there_is_no_key():
    msg = "Connection error."
    assert redact(msg, None) == msg
    assert redact(msg, "") == msg


def test_redact_will_not_shred_a_message_for_a_too_short_key():
    """`"".replace()` would insert the mask between every character, and a short
    `api_key` from a test or a misconfiguration shouldn't mangle the error."""
    assert redact("Connection error.", "sk-test") == "Connection error."


def test_redact_accepts_a_non_string_value():
    err = ValueError(f"boom {FAKE_KEY}")
    assert FAKE_KEY not in redact(err, FAKE_KEY)


def test_min_key_length_matches_the_frontend():
    # _web/src/lib/byok.js pins the same number; the two have to agree or a key
    # the browser accepts gets rejected by the server.
    assert MIN_KEY_LENGTH == 24


# --- the SDK boundary, where redaction actually matters ---------------------


class _FailingMessages:
    def __init__(self, error):
        self._error = error

    def parse(self, **_kwargs):
        raise self._error


class _FailingClient:
    def __init__(self, error):
        self.messages = _FailingMessages(error)


def test_an_sdk_error_quoting_the_key_reaches_the_caller_redacted():
    """`ExtractionUnavailable` becomes a 503 body. If the SDK echoes the request
    it failed on, the caller's key must not ride along."""
    err = anthropic.APIConnectionError(
        message=f"auth failed (x-api-key: {FAKE_KEY})",
        request=httpx.Request("POST", "https://api.anthropic.com"),
    )
    config = with_api_key(API_CONFIG, FAKE_KEY)
    extractor = ClaudeExtractor(config, client=_FailingClient(err))

    with pytest.raises(ExtractionUnavailable) as raised:
        extractor.extract(text="anything")

    message = str(raised.value)
    assert FAKE_KEY not in message
    assert REDACTED in message
    assert "auth failed" in message  # still diagnosable


# --- config helpers ---------------------------------------------------------


def test_with_api_key_copies_rather_than_mutating():
    """Two concurrent requests must not be able to see each other's key."""
    swapped = with_api_key(API_CONFIG, FAKE_KEY)
    assert swapped.api_key == FAKE_KEY
    assert API_CONFIG.api_key is None  # the shared config is untouched
    assert swapped is not API_CONFIG
    # Everything else rides along unchanged.
    assert swapped.text_model == API_CONFIG.text_model
    assert swapped.provider is API_CONFIG.provider


def test_with_api_key_makes_an_unconfigured_api_config_usable():
    assert API_CONFIG.configured is False
    assert with_api_key(API_CONFIG, FAKE_KEY).configured is True


def test_byok_is_accepted_for_the_api_provider():
    assert byok_accepted(API_CONFIG) is True


def test_byok_is_refused_for_the_subscription_provider():
    """The CLI authenticates as whoever is logged in locally. Someone else's key
    is useless to it, and is never handed to a subprocess."""
    assert byok_accepted(CLI_CONFIG) is False


def test_extraction_available_ignores_a_byok_key_it_cannot_see():
    """The server reports what it can do *unaided* — the browser's key is not its
    business. The client combines the two answers."""
    assert extraction_available(API_CONFIG) is False
    assert extraction_available(with_api_key(API_CONFIG, FAKE_KEY)) is True
