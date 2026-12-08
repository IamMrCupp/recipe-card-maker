# `_app/` — recipe app backend (Phase 3)

The cross-platform recipe app: capture recipes (by hand, website, photo,
social), store them, browse/search, and print recipe cards. See the project
plan (`plan.md` Phase 3) and `phase-3-checklist.md` for the full roadmap.

## Why the leading underscore

The repo treats any `_`-prefixed top-level directory as **build-invisible
machinery** — both `recipe_parser.find_recipes()` and the `Makefile`'s `find`
skip them, which is how `_tools/` and `_templates/` stay out of the recipe
index and PDF build. The backend is machinery, not recipe content, so it lives
under `_app/` for the same reason. (Considered teaching the scanner an explicit
category allowlist instead; the underscore convention is simpler, already
enforced in two places, and reversible — revisit if it grates.)

## Architecture invariants (Phase 3)

1. **The database is the source of truth; markdown + PDF are export formats.**
2. **Nothing writes a recipe without a human confirming it** — every importer
   produces a *draft*, and a draft is confirmed before it is saved. In the app
   that confirmation is the hand-entry editor; for the assisted-creation CLI it
   is the draft file plus a second command (see below). Same contract, two
   media.
3. **Storage sits behind an interface**; the `Recipe` domain model is
   store-agnostic.

These keep the smart importers (§D) and images (§E) additive rather than
refactors. The backend reuses `_tools/` (parser + reportlab builders) as
library code via a `sys.path` shim — no reimplementation.

## Running it

```sh
pip install -r requirements-app.txt   # or requirements-dev.txt for lint+test
make serve                            # -> http://127.0.0.1:8000
```

`GET /health` returns `{"status": "ok"}`. Interactive API docs at `/docs`.

## AI-assisted creation (issue #50)

Two providers sit behind the one `Extractor` seam in `extraction.py`. They
differ only in **how the model is paid for** — identical output, and the
importers can't tell which one they got:

| `RCM_LLM_PROVIDER` | Auth | Runs | Class |
|---|---|---|---|
| `api` (default) | **BYOK** — `RCM_LLM_API_KEY` or `ANTHROPIC_API_KEY` | anywhere, hosted included | `ClaudeExtractor` |
| `cli` | **subscription** — a logged-in `claude` CLI | this machine only | `ClaudeCliExtractor` |

**Why the subscription path is local-only.** A Claude subscription is
authenticated interactively and per-user, with credentials in a machine's
keychain. The hosted app on the cluster has no `claude` binary and no way to log
one in, so it cannot borrow a subscription — it stays on the API provider, and
the container deliberately does not ship the CLI. Selecting `cli` where the
binary is missing degrades to `ExtractionUnavailable`, the same "enter it by
hand" path every importer already handles.

### The two-step CLI

For recipes the website importer can't reach — Cloudflare-challenge sites,
JS-only pages, or text copied from anywhere at all:

```sh
export RCM_LLM_PROVIDER=cli            # use the subscription

# 1. draft — writes a markdown file. No database, no corpus file, nothing else.
python -m _app.assist draft --url https://example.com/tart
python -m _app.assist draft --file pasted-page.txt --source-url https://example.com/tart
python -m _app.assist draft --text "200 g flour, 2 eggs, ..."

# 2. read the draft, fix whatever the model got wrong or left blank, then:
python -m _app.assist push _drafts/plum_tart.md                  # local store
python -m _app.assist push _drafts/plum_tart.md --api-url https://recipes.example.com
```

`make assist-draft URL=... | FILE=... | TEXT=...` and
`make assist-push DRAFT=... [CAT=...] [API_URL=...]` wrap the same thing.

The gap between the two commands **is** the review: the model proposes, a human
reads the file, and confirmation is a second deliberate command rather than a
`y/n` nobody reads. Drafts land in gitignored `_drafts/` — unreviewed model
output, staged outside the corpus, and invisible to `find_recipes()` thanks to
the leading underscore.

When `--url` hits a site that refuses automated clients, the error carries the
exact `--file ... --source-url ...` command to run instead. That handoff is the
point of the tool: a page a browser can open but the fetcher can't.

Recipes created this way get `source: assisted` provenance.

### Credentials

From the environment only — never a flag, since a bearer on a command line lands
in shell history, and never a file in the repo:

| Variable | What |
|---|---|
| `RCM_LLM_API_KEY` / `ANTHROPIC_API_KEY` | BYOK extraction key (`api` provider) |
| `RCM_API_TOKEN` / `RCM_AUTH_TOKEN` | bearer for `push --api-url`; the home base's `RCM_AUTH_TOKEN` |
| `RCM_API_URL` | default for `--api-url` |
| `RCM_LLM_CLI_BINARY` / `RCM_LLM_CLI_MODEL` / `RCM_LLM_CLI_TIMEOUT` | `cli` provider knobs (default `claude` / `haiku` / 120s) |

### Known gap: no photos on the subscription path

The API provider sends a photo as a base64 image block. `claude -p` has no image
input, so `ClaudeCliExtractor` is **text-only** and a photo raises
`ExtractionUnavailable` rather than quietly extracting from the prompt alone.
Photo import stays BYOK.

### Tests

`tests/test_cli_extractor.py`, `tests/test_llm_config.py` and
`tests/test_assist_cli.py` stub the provider, the fetch and the store, so the
suite needs no `claude` binary, no API key and no network. The built argv is
pinned by a test: an extraction runs with `--allowedTools ""` and
`--strict-mcp-config`, and if a future CLI renames those flags the test fails
rather than the provider silently running with tools enabled.
