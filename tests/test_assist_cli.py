"""Tests for the assisted-creation CLI (`python -m _app.assist`).

Stubs all the way down: a fake extractor instead of a model, a fake fetch
instead of the network, a temp SQLite store and a fake poster instead of the
home base. What's under test is the workflow contract — **draft writes a file
and nothing else; push is the only thing that creates a recipe** — plus the
error paths a human has to be able to act on.
"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from _app import assist
from _app.assist import AssistError, build_parser, draft, push
from _app.extraction import ExtractionUnavailable
from _app.sqlite_store import SQLiteRecipeStore
from _app.storage import Provenance

DRAFT_MD = """\
---
title: Plum Galette
category: tarts
cuisine:
source: assisted
source_url: https://example.com/galette
tags: [plum, tart]
active_time: 30m
total_time: 1h20m
yield: Serves 8
difficulty:
last_made:
rating:
notes:
---

# Plum Galette

A rustic free-form tart.

## Yield and timing

- Serves 8

## Ingredients

- 190 g plain flour
- 700 g ripe plums

## Method

1. Chill the pastry.
2. Bake at 200C for 40 minutes.
"""


class FakeExtractor:
    """Returns a fixed draft and records how it was called."""

    def __init__(self, markdown: str = DRAFT_MD, error: Exception | None = None):
        self._markdown = markdown
        self._error = error
        self.kwargs: dict | None = None

    def extract(self, **kwargs) -> str:
        self.kwargs = kwargs
        if self._error is not None:
            raise self._error
        return self._markdown


def parse(argv: list[str]):
    return build_parser().parse_args(argv)


@pytest.fixture
def out():
    return io.StringIO()


@pytest.fixture
def store(tmp_path):
    return SQLiteRecipeStore(db_path=tmp_path / "test.db")


# --- draft: writes a file, touches nothing else ---------------------------


def test_draft_writes_the_file_under_drafts_and_names_the_next_command(tmp_path, out):
    extractor = FakeExtractor()
    rc = draft(
        parse(["draft", "--text", "plum galette"]),
        extractor_factory=lambda: extractor,
        root=tmp_path,
        out_stream=out,
    )

    written = tmp_path / "_drafts" / "plum_galette.md"
    assert rc == 0
    assert written.read_text() == DRAFT_MD
    report = out.getvalue()
    assert str(written) in report
    assert "Plum Galette" in report
    assert "ingredients: 2" in report
    assert "method:      2 step(s)" in report
    assert "python -m _app.assist push" in report


def test_draft_creates_no_recipe(tmp_path, store, out):
    """The whole point of the two-step shape: a draft is not a recipe."""
    draft(
        parse(["draft", "--text", "plum galette"]),
        extractor_factory=lambda: FakeExtractor(),
        root=tmp_path,
        out_stream=out,
    )
    assert store.list() == []


def test_draft_honors_an_explicit_out_path(tmp_path, out):
    target = tmp_path / "elsewhere" / "mine.md"
    draft(
        parse(["draft", "--text", "x", "--out", str(target)]),
        extractor_factory=lambda: FakeExtractor(),
        root=tmp_path,
        out_stream=out,
    )
    assert target.read_text() == DRAFT_MD


def test_draft_stamps_assisted_provenance_by_default(tmp_path, out):
    extractor = FakeExtractor()
    draft(
        parse(["draft", "--text", "x"]),
        extractor_factory=lambda: extractor,
        root=tmp_path,
        out_stream=out,
    )
    assert extractor.kwargs["source"] == "assisted"


def test_draft_from_a_pasted_file_carries_the_source_url(tmp_path, out):
    """The blocked-site workflow: the text comes from a file, the URL by hand."""
    pasted = tmp_path / "page.txt"
    pasted.write_text("Plum Galette. 190 g flour. Bake it.", encoding="utf-8")
    extractor = FakeExtractor()

    draft(
        parse(
            [
                "draft",
                "--file",
                str(pasted),
                "--source-url",
                "https://www.allrecipes.com/blocked",
            ]
        ),
        extractor_factory=lambda: extractor,
        root=tmp_path,
        out_stream=out,
    )

    assert extractor.kwargs["text"].startswith("Plum Galette")
    assert extractor.kwargs["source_url"] == "https://www.allrecipes.com/blocked"


def test_draft_from_a_url_extracts_the_pages_visible_text(tmp_path, out):
    html = (
        "<html><body><h1>Plum Galette</h1><p>190 g flour</p><script>junk()</script></body></html>"
    )
    extractor = FakeExtractor()

    draft(
        parse(["draft", "--url", "https://example.com/galette"]),
        extractor_factory=lambda: extractor,
        fetch=lambda _url: html,
        root=tmp_path,
        out_stream=out,
    )

    assert "Plum Galette" in extractor.kwargs["text"]
    assert "190 g flour" in extractor.kwargs["text"]
    assert extractor.kwargs["source_url"] == "https://example.com/galette"


# --- draft: the failures that have to be actionable -----------------------


def test_a_bot_blocked_page_tells_the_user_how_to_paste_it_instead(tmp_path, out):
    """This is the case the whole tool exists for, so the error has to carry the
    exact next command rather than a status code."""

    def blocked(_url):
        raise assist.BlockedError("allrecipes.com refused us as an automated client")

    with pytest.raises(AssistError) as exc:
        draft(
            parse(["draft", "--url", "https://www.allrecipes.com/thing"]),
            extractor_factory=lambda: FakeExtractor(),
            fetch=blocked,
            root=tmp_path,
            out_stream=out,
        )

    message = str(exc.value)
    assert "--file page.txt" in message
    assert "--source-url https://www.allrecipes.com/thing" in message


def test_an_unsafe_url_is_refused(tmp_path, out):
    def unsafe(_url):
        raise assist.UnsafeURL("unsupported scheme: file")

    with pytest.raises(AssistError, match="refusing to fetch"):
        draft(
            parse(["draft", "--url", "file:///etc/passwd"]),
            extractor_factory=lambda: FakeExtractor(),
            fetch=unsafe,
            root=tmp_path,
            out_stream=out,
        )


def test_a_fetch_failure_is_reported_plainly(tmp_path, out):
    def boom(_url):
        raise assist.FetchError("timed out")

    with pytest.raises(AssistError, match="couldn't fetch that page"):
        draft(
            parse(["draft", "--url", "https://example.com"]),
            extractor_factory=lambda: FakeExtractor(),
            fetch=boom,
            root=tmp_path,
            out_stream=out,
        )


def test_a_missing_input_file_is_reported(tmp_path, out):
    with pytest.raises(AssistError, match="no such file"):
        draft(
            parse(["draft", "--file", str(tmp_path / "nope.txt")]),
            extractor_factory=lambda: FakeExtractor(),
            root=tmp_path,
            out_stream=out,
        )


@pytest.mark.parametrize("text", ["", "   \n  "])
def test_empty_input_is_rejected_before_spending_a_model_call(tmp_path, out, text):
    extractor = FakeExtractor()
    with pytest.raises(AssistError, match="input is empty"):
        draft(
            parse(["draft", "--text", text]),
            extractor_factory=lambda: extractor,
            root=tmp_path,
            out_stream=out,
        )
    assert extractor.kwargs is None


def test_an_unavailable_provider_writes_no_file(tmp_path, out):
    def unavailable():
        raise ExtractionUnavailable("`claude` isn't on PATH")

    with pytest.raises(AssistError, match="isn't available"):
        draft(
            parse(["draft", "--text", "x"]),
            extractor_factory=unavailable,
            root=tmp_path,
            out_stream=out,
        )
    assert not (tmp_path / "_drafts").exists()


def test_draft_requires_exactly_one_input():
    with pytest.raises(SystemExit):
        parse(["draft"])
    with pytest.raises(SystemExit):
        parse(["draft", "--text", "a", "--url", "https://example.com"])


# --- push: local store ----------------------------------------------------


def test_push_creates_the_recipe_in_the_local_store(tmp_path, store, out):
    path = tmp_path / "draft.md"
    path.write_text(DRAFT_MD, encoding="utf-8")

    rc = push(parse(["push", str(path)]), store_factory=lambda: store, out_stream=out)

    assert rc == 0
    [stored] = store.list()
    assert stored.markdown == DRAFT_MD
    assert stored.title == "Plum Galette"
    assert stored.source is Provenance.ASSISTED  # read from the draft's frontmatter
    assert stored.rel_path == "tarts/plum_galette.md"
    assert stored.source_url == "https://example.com/galette"
    assert "local store" in out.getvalue()
    assert stored.id in out.getvalue()


def test_push_says_which_database_it_wrote_to(tmp_path, store, out):
    """Local store and home base are different databases; never leave it implicit."""
    path = tmp_path / "draft.md"
    path.write_text(DRAFT_MD, encoding="utf-8")

    push(parse(["push", str(path)]), store_factory=lambda: store, out_stream=out)
    assert "not the home base" in out.getvalue()


def test_push_category_flag_overrides_the_frontmatter(tmp_path, store, out):
    path = tmp_path / "draft.md"
    path.write_text(DRAFT_MD, encoding="utf-8")

    push(
        parse(["push", str(path), "--category", "pastries"]),
        store_factory=lambda: store,
        out_stream=out,
    )

    assert store.list()[0].rel_path == "pastries/plum_galette.md"


def test_push_source_flag_overrides_the_drafts_provenance(tmp_path, store, out):
    path = tmp_path / "draft.md"
    path.write_text(DRAFT_MD, encoding="utf-8")

    push(
        parse(["push", str(path), "--source", "website"]),
        store_factory=lambda: store,
        out_stream=out,
    )

    assert store.list()[0].source is Provenance.WEBSITE


def test_an_unknown_frontmatter_source_falls_back_to_assisted(tmp_path, store, out):
    path = tmp_path / "draft.md"
    path.write_text(DRAFT_MD.replace("source: assisted", "source: telepathy"), encoding="utf-8")

    push(parse(["push", str(path)]), store_factory=lambda: store, out_stream=out)

    assert store.list()[0].source is Provenance.ASSISTED


def test_assisted_provenance_round_trips_through_the_store(tmp_path, store, out):
    """The new enum value has to survive the DB's String(16) column."""
    path = tmp_path / "draft.md"
    path.write_text(DRAFT_MD, encoding="utf-8")
    push(parse(["push", str(path)]), store_factory=lambda: store, out_stream=out)

    reloaded = store.get(store.list()[0].id)
    assert reloaded.source is Provenance.ASSISTED


# --- push: the hosted home base -------------------------------------------


class FakePoster:
    def __init__(self, response: dict | None = None, error: Exception | None = None):
        self.response = response or {"id": "abc123", "title": "Plum Galette"}
        self.error = error
        self.calls: list[tuple[str, dict, str | None]] = []

    def __call__(self, api_url: str, payload: dict, token: str | None) -> dict:
        self.calls.append((api_url, payload, token))
        if self.error is not None:
            raise self.error
        return self.response


def test_push_to_the_api_sends_the_markdown_and_the_bearer(tmp_path, store, monkeypatch, out):
    monkeypatch.setenv("RCM_API_TOKEN", "token-from-env")
    path = tmp_path / "draft.md"
    path.write_text(DRAFT_MD, encoding="utf-8")
    poster = FakePoster()

    rc = push(
        parse(["push", str(path), "--api-url", "https://recipes.example.com/"]),
        store_factory=lambda: store,
        poster=poster,
        out_stream=out,
    )

    assert rc == 0
    [(url, payload, token)] = poster.calls
    assert url == "https://recipes.example.com/"
    assert payload == {"markdown": DRAFT_MD, "source": "assisted"}
    assert token == "token-from-env"
    assert store.list() == []  # the hosted push must not also write locally
    assert "abc123" in out.getvalue()


def test_the_token_comes_from_the_environment_in_a_documented_order(
    tmp_path, store, monkeypatch, out
):
    """Never a flag — a bearer on the command line lands in shell history."""
    monkeypatch.setenv("RCM_AUTH_TOKEN", "home-base-token")
    path = tmp_path / "draft.md"
    path.write_text(DRAFT_MD, encoding="utf-8")
    poster = FakePoster()

    push(
        parse(["push", str(path), "--api-url", "https://h"]),
        store_factory=lambda: store,
        poster=poster,
        out_stream=out,
    )
    assert poster.calls[-1][2] == "home-base-token"

    monkeypatch.setenv("RCM_API_TOKEN", "explicit-token")
    push(
        parse(["push", str(path), "--api-url", "https://h"]),
        store_factory=lambda: store,
        poster=poster,
        out_stream=out,
    )
    assert poster.calls[-1][2] == "explicit-token"


def test_no_token_in_the_environment_sends_none(tmp_path, store, monkeypatch, out):
    monkeypatch.delenv("RCM_API_TOKEN", raising=False)
    monkeypatch.delenv("RCM_AUTH_TOKEN", raising=False)
    path = tmp_path / "draft.md"
    path.write_text(DRAFT_MD, encoding="utf-8")
    poster = FakePoster()

    push(
        parse(["push", str(path), "--api-url", "https://h"]),
        store_factory=lambda: store,
        poster=poster,
        out_stream=out,
    )
    assert poster.calls[-1][2] is None


def test_the_api_url_defaults_from_the_environment(monkeypatch):
    monkeypatch.setenv("RCM_API_URL", "https://recipes.example.com")
    assert build_parser().parse_args(["push", "d.md"]).api_url == "https://recipes.example.com"


def test_without_an_api_url_push_stays_local(monkeypatch):
    monkeypatch.delenv("RCM_API_URL", raising=False)
    assert build_parser().parse_args(["push", "d.md"]).api_url is None


# --- the real poster: URL, headers, and transport errors ------------------


class FakeResponse(io.BytesIO):
    """Minimal stand-in for what `urlopen` yields in a `with` block."""

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def capture_urlopen(monkeypatch, response: bytes = b'{"id":"abc123","title":"Plum Galette"}'):
    """Patch `urlopen` and hand back the list it records requests into."""
    seen: list = []

    def fake_urlopen(request, timeout=None):
        seen.append((request, timeout))
        return FakeResponse(response)

    monkeypatch.setattr(assist.urllib.request, "urlopen", fake_urlopen)
    return seen


def test_the_poster_posts_json_to_the_recipes_endpoint(monkeypatch):
    seen = capture_urlopen(monkeypatch)

    created = assist._post_recipe(
        "https://recipes.example.com/", {"markdown": DRAFT_MD, "source": "assisted"}, None
    )

    [(request, timeout)] = seen
    assert request.full_url == "https://recipes.example.com/api/recipes"
    assert request.method == "POST"
    assert request.get_header("Content-type") == "application/json"
    assert json.loads(request.data)["source"] == "assisted"
    assert timeout == assist.HTTP_TIMEOUT
    assert created == {"id": "abc123", "title": "Plum Galette"}


def test_the_poster_sends_the_bearer_only_when_there_is_one(monkeypatch):
    seen = capture_urlopen(monkeypatch)

    assist._post_recipe("https://h", {"markdown": DRAFT_MD}, "home-base-token")
    assert seen[-1][0].get_header("Authorization") == "Bearer home-base-token"

    assist._post_recipe("https://h", {"markdown": DRAFT_MD}, None)
    assert seen[-1][0].get_header("Authorization") is None


@pytest.mark.parametrize("code", [401, 403])
def test_a_rejected_bearer_says_which_variable_to_set(monkeypatch, code):
    def refuse(_request, timeout=None):
        raise urllib.error.HTTPError(
            url="https://h/api/recipes",
            code=code,
            msg="Unauthorized",
            hdrs=None,
            fp=io.BytesIO(b'{"detail":"not authenticated"}'),
        )

    monkeypatch.setattr(assist.urllib.request, "urlopen", refuse)

    with pytest.raises(AssistError, match="RCM_API_TOKEN"):
        assist._post_recipe("https://h", {"markdown": DRAFT_MD}, None)


def test_another_http_error_is_surfaced_with_its_body(monkeypatch):
    def refuse(_request, timeout=None):
        raise urllib.error.HTTPError(
            url="https://h/api/recipes",
            code=422,
            msg="Unprocessable",
            hdrs=None,
            fp=io.BytesIO(b'{"detail":"recipe needs a title"}'),
        )

    monkeypatch.setattr(assist.urllib.request, "urlopen", refuse)

    with pytest.raises(AssistError, match="422.*recipe needs a title"):
        assist._post_recipe("https://h", {"markdown": DRAFT_MD}, None)


def test_an_unreachable_home_base_is_reported_plainly(monkeypatch):
    def unreachable(_request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(assist.urllib.request, "urlopen", unreachable)

    with pytest.raises(AssistError, match="couldn't reach"):
        assist._post_recipe("https://h", {"markdown": DRAFT_MD}, None)


# --- push: validation -----------------------------------------------------


def test_push_rejects_a_draft_with_no_title(tmp_path, store, out):
    path = tmp_path / "draft.md"
    path.write_text("---\ntitle:\n---\n\nsome prose\n", encoding="utf-8")

    with pytest.raises(AssistError, match="no title"):
        push(parse(["push", str(path)]), store_factory=lambda: store, out_stream=out)
    assert store.list() == []


def test_push_rejects_an_empty_draft(tmp_path, store, out):
    path = tmp_path / "draft.md"
    path.write_text("   \n", encoding="utf-8")

    with pytest.raises(AssistError, match="empty"):
        push(parse(["push", str(path)]), store_factory=lambda: store, out_stream=out)


def test_push_reports_a_missing_draft_file(tmp_path, store, out):
    with pytest.raises(AssistError, match="no such draft"):
        push(
            parse(["push", str(tmp_path / "gone.md")]),
            store_factory=lambda: store,
            out_stream=out,
        )


# --- the round trip -------------------------------------------------------


def test_draft_then_push_lands_exactly_what_was_reviewed(tmp_path, store, out):
    """The contract of the two-step shape: push stores the bytes on disk, so an
    edit made during review is what gets saved."""
    draft(
        parse(["draft", "--text", "plum galette"]),
        extractor_factory=lambda: FakeExtractor(),
        root=tmp_path,
        out_stream=out,
    )
    written = tmp_path / "_drafts" / "plum_galette.md"
    edited = written.read_text().replace("700 g ripe plums", "800 g ripe plums")
    written.write_text(edited, encoding="utf-8")

    push(parse(["push", str(written)]), store_factory=lambda: store, out_stream=out)

    assert store.list()[0].markdown == edited
    assert "800 g ripe plums" in store.list()[0].markdown


# --- the CLI entry point --------------------------------------------------


def test_main_turns_an_assist_error_into_exit_1_without_a_traceback(monkeypatch, capsys):
    monkeypatch.setattr(assist, "draft", lambda _args: (_ for _ in ()).throw(AssistError("nope")))

    assert assist.main(["draft", "--text", "x"]) == 1
    assert "error: nope" in capsys.readouterr().err


def test_main_requires_a_subcommand():
    with pytest.raises(SystemExit):
        assist.main([])


def test_every_provenance_value_is_an_accepted_source():
    """The --source choices come from the enum, so they can't drift from it."""
    for provenance in Provenance:
        assert parse(["push", "d.md", "--source", provenance.value]).source == provenance.value


def test_the_poster_payload_is_json_serializable(tmp_path, store, out):
    path = tmp_path / "draft.md"
    path.write_text(DRAFT_MD, encoding="utf-8")
    poster = FakePoster()

    push(
        parse(["push", str(path), "--api-url", "https://h", "--category", "tarts"]),
        store_factory=lambda: store,
        poster=poster,
        out_stream=out,
    )

    payload = poster.calls[-1][1]
    assert json.loads(json.dumps(payload)) == payload
    assert payload["category"] == "tarts"
