"""AI-assisted recipe creation — the local, subscription-backed door.

The smart importers (§3.D) cover pages that can be fetched and parsed. This
covers the ones that can't: Cloudflare-challenge recipe sites, JS-only pages, or
a block of text copied out of anywhere at all. It runs **locally**, so it can use
a logged-in ``claude`` CLI and bill a Claude subscription instead of API credit
(see `_app/llm_config` for why the hosted app can't do that).

**Two commands, and the gap between them is the review.**

    python -m _app.assist draft --url https://example.com/tart
    python -m _app.assist draft --file pasted-page.txt --source-url https://...
    python -m _app.assist draft --text "..."
        -> writes a markdown draft to a file and prints the path. Touches no
           database, no corpus file, nothing.

    python -m _app.assist push _drafts/plum-tart.md
        -> creates the recipe, local store by default or the hosted API with
           --api-url.

Nothing here auto-writes a recipe. The model proposes a draft, a human reads and
edits the file, and the confirmation is a second deliberate command rather than a
y/n nobody reads. A draft is ordinary markdown in the corpus shape, so the review
happens in whatever editor the human already uses.

Credentials come from the environment only — never a flag (shell history) and
never a file in the repo:

    RCM_API_TOKEN / RCM_AUTH_TOKEN   bearer for --api-url
    RCM_API_URL                      default for --api-url
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from bs4 import BeautifulSoup

# importing the _app package puts _tools/ on sys.path (see _app/__init__.py)
from recipe_parser import Recipe, parse_recipe_text

from _app.extraction import ExtractionUnavailable, Extractor, get_extractor
from _app.sqlite_store import REPO_ROOT, SQLiteRecipeStore
from _app.storage import Provenance, RecipeStore, derive_rel_path
from _app.web_fetch import BlockedError, FetchError, UnsafeURL, safe_get

# Drafts are unreviewed model output, so they are staged outside the corpus and
# gitignored. The leading underscore also hides them from `find_recipes()` and
# the Makefile's find, so a draft can never be mistaken for a real recipe.
DRAFTS_DIRNAME = "_drafts"

DEFAULT_SOURCE = Provenance.ASSISTED
HTTP_TIMEOUT = 30.0

Poster = Callable[[str, dict, str | None], dict]


class AssistError(RuntimeError):
    """Something the user can act on. Printed without a traceback."""


# ---------------------------------------------------------------------------
# draft
# ---------------------------------------------------------------------------


def _page_text(url: str, *, fetch: Callable[[str], str]) -> str:
    """Fetch a page and reduce it to visible text — the same shape the website
    importer's LLM fallback feeds the model."""
    try:
        html = fetch(url)
    except BlockedError as exc:
        raise AssistError(
            f"{exc}\n\n"
            "That site refuses automated clients, which is exactly the case this tool "
            "exists for. Open the page in a browser, select the recipe, copy it to a "
            "file, and run:\n\n"
            f"    python -m _app.assist draft --file page.txt --source-url {url}"
        ) from exc
    except UnsafeURL as exc:
        raise AssistError(f"refusing to fetch that URL: {exc}") from exc
    except FetchError as exc:
        raise AssistError(f"couldn't fetch that page: {exc}") from exc
    return BeautifulSoup(html, "html.parser").get_text(" ", strip=True)


def _gather_input(args, *, fetch: Callable[[str], str]) -> tuple[str, str | None]:
    """Resolve the draft's input text and its provenance URL."""
    if args.url:
        return _page_text(args.url, fetch=fetch), args.url
    if args.file:
        path = Path(args.file)
        if not path.is_file():
            raise AssistError(f"no such file: {path}")
        text = path.read_text(encoding="utf-8", errors="replace")
    else:
        text = args.text
    if not text.strip():
        raise AssistError("nothing to extract from — the input is empty")
    return text, args.source_url


def _draft_path(markdown: str, out: str | None, *, root: Path) -> Path:
    """Where the draft lands: --out, else `_drafts/<slug>.md` off the repo root."""
    if out:
        return Path(out)
    slug = parse_recipe_text(markdown).slug or "draft"
    return root / DRAFTS_DIRNAME / f"{slug}.md"


def draft(
    args,
    *,
    extractor_factory: Callable[[], Extractor] = get_extractor,
    fetch: Callable[[str], str] = safe_get,
    root: Path = REPO_ROOT,
    out_stream=sys.stdout,
) -> int:
    text, source_url = _gather_input(args, fetch=fetch)
    try:
        extractor = extractor_factory()
        markdown = extractor.extract(text=text, source_url=source_url, source=args.source)
    except ExtractionUnavailable as exc:
        raise AssistError(f"AI extraction isn't available: {exc}") from exc

    path = _draft_path(markdown, args.out, root=root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(markdown, encoding="utf-8")

    recipe = parse_recipe_text(markdown)
    print(f"draft written: {path}", file=out_stream)
    print(f"  title:       {recipe.title}", file=out_stream)
    print(f"  ingredients: {len(_section_items(recipe, 'Ingredients'))}", file=out_stream)
    print(f"  method:      {len(_section_items(recipe, 'Method'))} step(s)", file=out_stream)
    print(
        "\nRead it, fix anything the model got wrong or left blank, then:\n"
        f"    python -m _app.assist push {path}",
        file=out_stream,
    )
    return 0


def _section_items(recipe: Recipe, name: str) -> list[str]:
    """Count one section's entries, for the draft summary line.

    The parser only fills `blocks` when a section has `###` subsections (say a
    galette's "For the pastry" / "For the filling"); a plain list lands in
    `prose`. Both shapes have to be counted or the summary reads zero.
    """
    for section in recipe.sections:
        if section.name == name:
            if section.blocks:
                return [item for block in section.blocks.values() for item in block]
            return list(section.prose)
    return []


# ---------------------------------------------------------------------------
# push
# ---------------------------------------------------------------------------


def _validated(markdown: str) -> Recipe:
    """Same rule the write API enforces: it has to parse and have a title."""
    if not markdown.strip():
        raise AssistError("that draft is empty")
    recipe = parse_recipe_text(markdown)
    if not (recipe.meta.get("title") or recipe.title != "untitled"):
        raise AssistError(
            "that draft has no title — add a frontmatter `title:` or an `# H1` heading"
        )
    return recipe


def _resolve_source(recipe: Recipe, override: str | None) -> Provenance:
    """Provenance: --source wins, else whatever `draft` stamped into the
    frontmatter, else `assisted`."""
    if override:
        return Provenance(override)
    meta = recipe.meta.get("source")
    if isinstance(meta, str) and meta.strip():
        try:
            return Provenance(meta.strip().lower())
        except ValueError:
            pass
    return DEFAULT_SOURCE


def _api_token() -> str | None:
    return os.environ.get("RCM_API_TOKEN") or os.environ.get("RCM_AUTH_TOKEN") or None


def _post_recipe(api_url: str, payload: dict, token: str | None) -> dict:
    """POST a new recipe to the hosted API.

    stdlib rather than httpx: a local tool should need nothing beyond the
    interpreter to talk to the home base, and this is the one HTTP call it makes.
    """
    url = api_url.rstrip("/") + "/api/recipes"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:400]
        hint = ""
        if exc.code in (401, 403):
            hint = " — set RCM_API_TOKEN to the home base's RCM_AUTH_TOKEN"
        raise AssistError(f"{url} returned {exc.code}{hint}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise AssistError(f"couldn't reach {url}: {exc.reason}") from exc


def push(
    args,
    *,
    store_factory: Callable[[], RecipeStore] = SQLiteRecipeStore,
    poster: Poster = _post_recipe,
    out_stream=sys.stdout,
) -> int:
    path = Path(args.file)
    if not path.is_file():
        raise AssistError(f"no such draft: {path}")
    markdown = path.read_text(encoding="utf-8")
    recipe = _validated(markdown)
    source = _resolve_source(recipe, args.source)
    source_url = recipe.meta.get("source_url") or None

    if args.api_url:
        payload: dict = {"markdown": markdown, "source": source.value}
        if args.category:
            payload["category"] = args.category
        created = poster(args.api_url, payload, _api_token())
        print(f"pushed to {args.api_url.rstrip('/')} (hosted)", file=out_stream)
        print(f"  id:    {created.get('id')}", file=out_stream)
        print(f"  title: {created.get('title')}", file=out_stream)
    else:
        store = store_factory()
        stored = store.create(
            markdown,
            source=source,
            rel_path=derive_rel_path(recipe, args.category),
            source_url=source_url if isinstance(source_url, str) else None,
        )
        print("pushed to the local store (not the home base)", file=out_stream)
        print(f"  id:    {stored.id}", file=out_stream)
        print(f"  title: {stored.title}", file=out_stream)
        print(f"  path:  {stored.rel_path or '(uncategorized)'}", file=out_stream)
    print(f"  source: {source.value}", file=out_stream)
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m _app.assist",
        description="AI-assisted recipe creation: draft a recipe, review it, then push it.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sources = [p.value for p in Provenance]

    d = sub.add_parser("draft", help="extract a markdown draft; writes a file, nothing else")
    source_in = d.add_mutually_exclusive_group(required=True)
    source_in.add_argument("--url", help="fetch this page and extract from its text")
    source_in.add_argument("--file", help="extract from this text file (a pasted page)")
    source_in.add_argument("--text", help="extract from this literal text")
    d.add_argument(
        "--source-url",
        help="provenance URL to stamp when the text was pasted from a page --url can't fetch",
    )
    d.add_argument(
        "--source",
        choices=sources,
        default=DEFAULT_SOURCE.value,
        help=f"provenance to record (default: {DEFAULT_SOURCE.value})",
    )
    d.add_argument("--out", help=f"write here instead of {DRAFTS_DIRNAME}/<slug>.md")

    p = sub.add_parser("push", help="create the recipe from a reviewed draft file")
    p.add_argument("file", help="the draft markdown file")
    p.add_argument("--category", help="corpus category (folder); else the frontmatter's")
    p.add_argument("--source", choices=sources, help="override the draft's provenance")
    p.add_argument(
        "--api-url",
        default=os.environ.get("RCM_API_URL"),
        help="push to the hosted API at this base URL instead of the local store "
        "(default: $RCM_API_URL; bearer from $RCM_API_TOKEN or $RCM_AUTH_TOKEN)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handler = draft if args.command == "draft" else push
    try:
        return handler(args)
    except AssistError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
