"""BYOK (bring-your-own-key) credentials for the hosted app.

The hosted deployment cannot borrow a Claude subscription — that auth is
interactive, per-machine keychain OAuth, and there is no `claude` binary in the
container (see `plan-ai-assisted-creation.md`). So assisted import on
`recipes.mrcupp.com` runs on a key the **caller** supplies, one request at a time.

This module is the whole of the server's involvement with that key:

1. name the single header it arrives on (`main.py` reads it off the request),
2. check its shape before anything is spent on it,
3. keep it out of logs and response bodies.

**Nothing here stores a key.** It is never written to the DB, never logged, never
echoed back, and never handed to a subprocess — the `cli` provider refuses a
caller-supplied key outright rather than passing it along (`byok_accepted()` in
`llm_config` is what the capabilities endpoint reports). The key lives in the
caller's browser; the server holds it for the life of one request.
"""

from __future__ import annotations

#: The header a caller passes their own key in. Same-origin, over the already
#: authenticated channel (Phase 4α cookie or bearer) — never a query parameter,
#: which would land the key in access logs and browser history.
HEADER_NAME = "X-Anthropic-Api-Key"

KEY_PREFIX = "sk-ant-"
#: Shortest value worth sending to the API. Real keys are far longer; this only
#: has to be long enough that `redact()` can never match a trivial substring.
MIN_KEY_LENGTH = 24
REDACTED = "sk-ant-***"


class InvalidKey(ValueError):
    """The supplied value isn't shaped like an Anthropic API key."""


def validate_key_shape(raw: str) -> str:
    """Return the cleaned key, or raise `InvalidKey`.

    A shape check, not an auth check — it catches the paste mistakes (a truncated
    copy, a password, a whole `export` line) without spending a billed call to
    find out. A revoked or wrong-account key still has to fail at the API, and
    that failure comes back redacted.

    The error deliberately never quotes the value it rejected.
    """
    key = raw.strip()
    if not key:
        raise InvalidKey("no API key supplied")
    if not key.startswith(KEY_PREFIX):
        raise InvalidKey(f"that doesn't look like an Anthropic API key (expected `{KEY_PREFIX}…`)")
    if len(key) < MIN_KEY_LENGTH:
        raise InvalidKey("that API key looks truncated — copy the whole value")
    if any(c.isspace() for c in key):
        raise InvalidKey("that API key contains whitespace — copy just the key")
    return key


def redact(value: object, *keys: str | None) -> str:
    """`str(value)` with any of `keys` masked.

    Applied where a foreign error string becomes a response body: an SDK error
    may quote the request it failed on, and a caller's key has no business
    appearing in a 503 detail, a traceback or a log line.
    """
    text = str(value)
    for key in keys:
        # Guard the empty/short case: `"".replace()` would shred the message.
        if key and len(key) >= MIN_KEY_LENGTH:
            text = text.replace(key, REDACTED)
    return text
