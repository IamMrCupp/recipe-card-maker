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

---

## BYOK assisted import in the web UI (issue #52)

The hosted app can't borrow a subscription, so on `recipes.mrcupp.com` the
assisted paths run on **the caller's own Anthropic API key**.

### The key is never stored server-side

It lives in the browser (`localStorage`, `_web/src/lib/byok.js`) and rides the
`X-Anthropic-Api-Key` header on the three LLM-backed import requests — same
origin, over the channel the caller already authenticated on. The server holds it
for the life of one request.

Not a style preference; two concrete reasons:

- **There is no user to store it against.** 4α auth is a single shared password
  plus a static bearer. Per-user key storage means inventing a user model first.
- **The nightly backup would carry it off-box.** `recipe-box-backup` copies the
  SQLite file to NFS every night. A stored key would be in those copies, in the
  disaster-recovery path, and in any future corpus export — and encrypting it
  would mean a second secret with its own rotation story.

`_app/byok.py` is the whole of the server's involvement: name the header, check
the key's shape, and keep it out of logs and bodies. The deployment-wide
`RCM_LLM_API_KEY` still works and still wins nothing — **precedence is request
header > server env**, so a caller's key overrides the deployment's.

### Capabilities became two questions

The server can't see the caller's browser, so it stops trying to answer the whole
question:

```json
{ "llm_extraction": false, "byok": true }
```

| Field | Means |
|---|---|
| `llm_extraction` | the server can extract **unaided** — a server-side key, or the `cli` provider on a local machine. Unchanged from before, so pre-#52 clients still work |
| `byok` | the server will use a key the caller supplies. **False for the `cli` provider**, which authenticates as whoever is logged into the local CLI — someone else's key is useless to it and is never handed to a subprocess |

The client combines them (`assistStatus()` in `_web/src/lib/byok.js`):
`llm_extraction || (byok && hasLocalKey())`. A `byok` server with no local key
shows "add your API key"; a non-`byok` server shows today's "not configured on
this server". Either way "enter it by hand" stays one click away.

A key sent to a server that doesn't accept one is a **400**, not a silent
discard — the caller should stop sending it.

### The review gap didn't move

All three import routes already return an **unsaved** draft that opens in the
hand-entry editor, and saving is a human pressing Save. BYOK unlocks those
routes; it adds no new write path and no one-click "AI creates recipe". The CLI's
`draft`/`push` gap and the UI's fetch/Save gap are the same gap.

### Blocked-site handoff

URL import still can't reach Cloudflare-challenge sites. On any failure the page
now offers *"paste it instead"*, linking to
`/import/social?source_url=<the url>`; `POST /api/import/social` takes an optional
`source_url` so a recipe that arrived by paste still records where it came from.
Same move as the CLI's `assist draft --file page.txt --source-url <url>`.

### Tests

`tests/test_byok.py` (shape validation, redaction, config copying),
`tests/test_api_byok.py` (the header at the route boundary, capabilities, the
rejections, provenance) and `_web/tests/byok.test.js` (key custody, masking, the
gating rule). No live model, no network, and **no real key in any fixture** — the
fake is an obvious `sk-ant-…TEST` string. Two tests exist specifically to keep a
key out of a response body: one at the SDK boundary and one through the real
route.

**Not verified live.** The hosted BYOK path still needs Anthropic API billing
(separate from a Max subscription), which is the same block that parked the
original live-LLM leg. The `cli` provider remains the live-verified one.
