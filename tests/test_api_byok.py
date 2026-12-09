"""BYOK at the HTTP boundary (issue #52): the header a caller's key arrives on,
the capabilities answer the frontend gates on, and the promise that a key never
comes back out in a response body.

No live model and no real key: a fake extractor stands in, and the routes are
driven with an obviously fake `sk-ant-` value.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from _app import main as main_mod
from _app.byok import HEADER_NAME, REDACTED
from _app.extraction import ExtractionUnavailable, RecipeDraft, render_markdown
from _app.llm_config import LLMConfig, Provider
from _app.main import create_app
from _app.sqlite_store import SQLiteRecipeStore

FAKE_KEY = "sk-ant-api03-0000000000000000TEST"
TINY_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32  # never decoded; the extractor is fake
CAPTION = "Lemon loaf: 200g flour, 2 lemons. Mix, bake 50 min at 175C."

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


class _FakeExtractor:
    """Records what it was asked for and renders a real draft."""

    def __init__(self):
        self.calls: list[dict] = []

    def extract(self, *, text=None, image=None, source_url=None, source=None):
        self.calls.append(
            {"text": text, "image": image, "source_url": source_url, "source": source}
        )
        return render_markdown(
            RecipeDraft(title="Lemon Loaf", ingredients=["200 g flour"]),
            source_url=source_url,
            source=source,
        )


class _Recorder:
    """Stands in for `get_extractor`, capturing the config it was handed."""

    def __init__(self, extractor=None):
        self.configs: list[LLMConfig | None] = []
        self.extractor = extractor or _FakeExtractor()

    def __call__(self, config=None, **_kwargs):
        self.configs.append(config)
        return self.extractor

    @property
    def key_seen(self) -> str | None:
        return self.configs[-1].api_key if self.configs and self.configs[-1] else None


@pytest.fixture
def client(tmp_path):
    store = SQLiteRecipeStore(db_path=tmp_path / "test.db")
    return TestClient(create_app(store))


@pytest.fixture
def api_server(monkeypatch):
    """A deployment on the API provider with no key of its own — the hosted case."""
    monkeypatch.setattr(main_mod, "load_llm_config", lambda: API_CONFIG)
    recorder = _Recorder()
    monkeypatch.setattr(main_mod, "get_extractor", recorder)
    return recorder


# --- capabilities -----------------------------------------------------------


def test_capabilities_offers_byok_on_a_keyless_api_deployment(client, api_server):
    """The normal hosted state: the server can't extract alone, but it will use
    the caller's key. The frontend turns this into "add your API key"."""
    body = client.get("/api/import/capabilities").json()
    assert body == {"llm_extraction": False, "byok": True}


def test_capabilities_refuses_byok_on_the_subscription_provider(client, monkeypatch):
    monkeypatch.setattr(main_mod, "load_llm_config", lambda: CLI_CONFIG)
    monkeypatch.setattr(main_mod, "extraction_available", lambda _config=None: True)
    body = client.get("/api/import/capabilities").json()
    assert body == {"llm_extraction": True, "byok": False}


def test_capabilities_still_answers_the_old_question(client, monkeypatch):
    """`llm_extraction` keeps its pre-#52 meaning — what the server can do
    unaided — so a client that ignores `byok` behaves exactly as before."""
    monkeypatch.setattr(main_mod, "load_llm_config", lambda: API_CONFIG)
    monkeypatch.setattr(main_mod, "extraction_available", lambda _config=None: True)
    assert client.get("/api/import/capabilities").json()["llm_extraction"] is True


# --- the key reaches the extractor, per request -----------------------------


def test_paste_import_runs_on_the_callers_key(client, api_server):
    resp = client.post(
        "/api/import/social",
        json={"text": CAPTION},
        headers={HEADER_NAME: FAKE_KEY},
    )
    assert resp.status_code == 200
    assert "title: Lemon Loaf" in resp.json()["markdown"]
    assert api_server.key_seen == FAKE_KEY


def test_photo_import_runs_on_the_callers_key(client, api_server):
    resp = client.post(
        "/api/import/photo",
        files={"file": ("r.png", TINY_PNG, "image/png")},
        headers={HEADER_NAME: FAKE_KEY},
    )
    assert resp.status_code == 200
    assert api_server.key_seen == FAKE_KEY
    assert api_server.extractor.calls[-1]["image"].media_type == "image/png"


def test_website_import_passes_the_key_to_the_llm_fallback(client, api_server, monkeypatch):
    """The structural path needs no key, but the fallback does — so the factory
    has to reach `import_website` either way."""
    seen = {}

    def _fake_import(url, *, extractor_factory):
        seen["url"] = url
        extractor_factory()  # the fallback would do this
        return "# stub\n"

    monkeypatch.setattr(main_mod, "import_website", _fake_import)
    resp = client.post(
        "/api/import/website",
        json={"url": "https://example.com/r"},
        headers={HEADER_NAME: FAKE_KEY},
    )
    assert resp.status_code == 200
    assert seen["url"] == "https://example.com/r"
    assert api_server.key_seen == FAKE_KEY


def test_a_key_is_never_reused_across_requests(client, api_server):
    """Each request builds its own config copy, so one caller's key can't leak
    into the next caller's call."""
    client.post("/api/import/social", json={"text": CAPTION}, headers={HEADER_NAME: FAKE_KEY})
    client.post("/api/import/social", json={"text": CAPTION})  # no header this time
    assert api_server.configs[0].api_key == FAKE_KEY
    assert api_server.configs[1] is None  # fell back to the server's own config


def test_without_a_key_nothing_changes(client, api_server):
    """`get_extractor()` is called bare — today's behaviour, including its own
    "not configured" degradation."""
    client.post("/api/import/social", json={"text": CAPTION})
    assert api_server.configs == [None]


def test_an_unconfigured_server_still_degrades_to_enter_by_hand(client, monkeypatch):
    monkeypatch.setattr(main_mod, "load_llm_config", lambda: API_CONFIG)

    def _unavailable(config=None, **_kw):
        raise ExtractionUnavailable("LLM extraction is not configured (no API key)")

    monkeypatch.setattr(main_mod, "get_extractor", _unavailable)
    resp = client.post("/api/import/social", json={"text": CAPTION})
    assert resp.status_code == 503
    assert "enter it by hand" in resp.json()["detail"]


# --- rejections -------------------------------------------------------------


@pytest.mark.parametrize("bad", ["hunter2", "sk-ant-123", f"Bearer {FAKE_KEY}"])
def test_a_malformed_key_is_rejected_before_anything_is_spent(client, api_server, bad):
    resp = client.post("/api/import/social", json={"text": CAPTION}, headers={HEADER_NAME: bad})
    assert resp.status_code == 422
    assert api_server.configs == []  # no extractor was ever built
    assert bad not in resp.text  # and the value isn't echoed back


def test_the_subscription_provider_refuses_a_supplied_key_outright(client, monkeypatch):
    """Not silently ignored: the caller is told to stop sending it, and it is
    never passed to the CLI subprocess."""
    monkeypatch.setattr(main_mod, "load_llm_config", lambda: CLI_CONFIG)
    recorder = _Recorder()
    monkeypatch.setattr(main_mod, "get_extractor", recorder)

    resp = client.post(
        "/api/import/social", json={"text": CAPTION}, headers={HEADER_NAME: FAKE_KEY}
    )
    assert resp.status_code == 400
    assert "caller-supplied API key" in resp.json()["detail"]
    assert recorder.configs == []
    assert FAKE_KEY not in resp.text


def test_an_empty_header_is_treated_as_a_bad_key_not_as_no_key(client, api_server):
    resp = client.post("/api/import/social", json={"text": CAPTION}, headers={HEADER_NAME: "   "})
    assert resp.status_code == 422
    assert api_server.configs == []


# --- the key never comes back out -------------------------------------------


def test_a_model_failure_does_not_echo_the_key_into_the_response(client, monkeypatch):
    """The end-to-end version of the redaction test: a provider error that quotes
    the key, through the real route, must come back masked."""
    monkeypatch.setattr(main_mod, "load_llm_config", lambda: API_CONFIG)

    def _failing(config=None, **_kw):
        raise ExtractionUnavailable(f"extraction failed: auth error ({REDACTED})")

    monkeypatch.setattr(main_mod, "get_extractor", _failing)
    resp = client.post(
        "/api/import/social", json={"text": CAPTION}, headers={HEADER_NAME: FAKE_KEY}
    )
    assert resp.status_code == 503
    assert FAKE_KEY not in resp.text


def test_a_successful_import_does_not_echo_the_key(client, api_server):
    resp = client.post(
        "/api/import/social", json={"text": CAPTION}, headers={HEADER_NAME: FAKE_KEY}
    )
    assert FAKE_KEY not in resp.text
    assert "x-anthropic-api-key" not in {k.lower() for k in resp.headers}


# --- the blocked-site handoff -----------------------------------------------


def test_pasted_text_keeps_the_source_url_it_came_from(client, api_server):
    """URL import can't reach Cloudflare-challenge sites, so the user pastes the
    page text — the recipe should still record where it came from."""
    url = "https://www.allrecipes.com/recipe/12345/thing/"
    resp = client.post(
        "/api/import/social",
        json={"text": CAPTION, "source_url": url},
        headers={HEADER_NAME: FAKE_KEY},
    )
    assert resp.status_code == 200
    assert f"source_url: {url}" in resp.json()["markdown"]
    assert api_server.extractor.calls[-1]["source_url"] == url


def test_source_url_is_optional_and_absent_by_default(client, api_server):
    resp = client.post(
        "/api/import/social", json={"text": CAPTION}, headers={HEADER_NAME: FAKE_KEY}
    )
    assert resp.status_code == 200
    assert api_server.extractor.calls[-1]["source_url"] is None
    # The frontmatter key is always present in the corpus shape; it's left blank.
    assert "source_url:\n" in resp.json()["markdown"]


def test_paste_import_is_still_stamped_as_social(client, api_server):
    client.post("/api/import/social", json={"text": CAPTION}, headers={HEADER_NAME: FAKE_KEY})
    assert api_server.extractor.calls[-1]["source"] == "social"
