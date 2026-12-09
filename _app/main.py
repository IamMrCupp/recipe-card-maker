"""FastAPI application entry point for the recipe app backend.

Phase 3 §3.A.1 (skeleton) + §3.B.1 (read API) + §3.B.2 (serves the PWA).

  GET /health                         liveness probe
  GET /api/recipes?category=&tag=     list (summaries), optional filters
  GET /api/search?q=                  free-text search (summaries)
  GET /api/recipes/{id}               one recipe (detail: markdown + structure)
  GET /<anything else>                the SvelteKit SPA (served from _web/build)

The JSON API lives under ``/api`` so it can't collide with the SPA's own
client-side routes (e.g. the browser path ``/recipes/{id}`` is a page, while
``/api/recipes/{id}`` is its data). Everything not under ``/api`` (or ``/health``
/ ``/docs``) falls through to the SPA, with a fallback to ``index.html`` for
deep links. If the frontend hasn't been built, the API still works.

The backend reuses the build tooling in ``_tools/`` as library code (importing
the ``_app`` package puts ``_tools/`` on sys.path — see __init__). The store
lives on ``app.state`` — injected for tests, otherwise created lazily.
"""

from __future__ import annotations

import mimetypes
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import make_cards_pdf
import make_full_pdf
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response
from recipe_parser import Recipe, parse_recipe_text

from _app import auth
from _app.blob_store import BlobStore
from _app.byok import HEADER_NAME as BYOK_HEADER
from _app.byok import InvalidKey, validate_key_shape
from _app.extraction import Extractor, get_extractor
from _app.llm_config import byok_accepted, extraction_available, load_llm_config, with_api_key
from _app.photo_import import IMAGE_TYPES, MAX_IMAGE_BYTES, import_photo
from _app.schemas import (
    ImportCapabilities,
    ImportDraft,
    LoginRequest,
    RecipeCreate,
    RecipeDetail,
    RecipeSummary,
    RecipeUpdate,
    SocialImportRequest,
    WebsiteImportRequest,
)
from _app.social_import import import_social
from _app.sqlite_store import SQLiteRecipeStore
from _app.storage import RecipeStore, derive_rel_path
from _app.web_fetch import FetchError, UnsafeURL
from _app.web_import import ImportUnavailable, import_website


def byok_extractor(
    byok_key: Annotated[str | None, Header(alias=BYOK_HEADER)] = None,
) -> Callable[[], Extractor]:
    """Per-request extractor factory, honouring a caller-supplied API key.

    The hosted app can't borrow a Claude subscription, so assisted import there
    runs on the caller's own key (see `_app/byok.py`). Precedence is **request
    header > deployment config**: a caller's key wins over `RCM_LLM_API_KEY`.

    Without the header this is exactly today's behaviour — `get_extractor()` on
    the server's own config, which still degrades to `ExtractionUnavailable` when
    nothing is configured. The config copy is per-request, so two callers' keys
    can never cross.
    """
    if byok_key is None:
        return get_extractor
    config = load_llm_config()
    if not byok_accepted(config):
        # The `cli` provider authenticates as whoever is logged into the local
        # CLI; someone else's key is not usable and will not be passed on. Say so
        # plainly rather than ignoring it — the caller should stop sending it.
        raise HTTPException(
            status_code=400,
            detail="this server doesn't accept a caller-supplied API key",
        )
    try:
        key = validate_key_shape(byok_key)
    except InvalidKey as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    byok_config = with_api_key(config, key)
    return lambda: get_extractor(config=byok_config)


ExtractorDep = Annotated[Callable[[], Extractor], Depends(byok_extractor)]

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_BUILD_DIR = (REPO_ROOT / "_web" / "build").resolve()

# Some platforms don't know .webmanifest; make sure it's served with a sane type.
mimetypes.add_type("application/manifest+json", ".webmanifest")


def get_store(request: Request) -> RecipeStore:
    """Dependency: the app's RecipeStore, created lazily on first use if unset."""
    store = request.app.state.store
    if store is None:
        store = SQLiteRecipeStore()
        request.app.state.store = store
    return store


StoreDep = Annotated[RecipeStore, Depends(get_store)]


def get_blob_store(request: Request) -> BlobStore:
    """Dependency: the app's image BlobStore, created lazily on first use if unset."""
    blobs = request.app.state.blob_store
    if blobs is None:
        blobs = BlobStore()
        request.app.state.blob_store = blobs
    return blobs


BlobStoreDep = Annotated[BlobStore, Depends(get_blob_store)]


def _validated_recipe(markdown: str) -> Recipe:
    """Parse and sanity-check submitted markdown. 422 if it has no usable title."""
    if not markdown.strip():
        raise HTTPException(status_code=422, detail="markdown is empty")
    recipe = parse_recipe_text(markdown)
    has_title = bool(recipe.meta.get("title")) or recipe.title != "untitled"
    if not has_title:
        raise HTTPException(
            status_code=422,
            detail="recipe needs a title (a frontmatter `title:` or an `# H1` heading)",
        )
    return recipe


def _build_pdf_response(
    store: RecipeStore,
    recipe_id: str,
    build: Callable[[Recipe, Path], None],
    suffix: str,
) -> Response:
    """Render a recipe to PDF via the existing reportlab builder and stream it back."""
    stored = store.get(recipe_id)
    if stored is None:
        raise HTTPException(status_code=404, detail="recipe not found")
    recipe = stored.recipe
    filename = f"{recipe.slug}{suffix}.pdf"
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / filename
        build(recipe, out)
        data = out.read_bytes()
    return Response(
        content=data,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


def create_app(
    store: RecipeStore | None = None,
    web_build_dir: Path | None = None,
    blob_store: BlobStore | None = None,
) -> FastAPI:
    """Build the FastAPI app. Pass `store` / `web_build_dir` / `blob_store` in tests;
    otherwise defaults apply."""
    app = FastAPI(title="recipe-card-maker", version="0.1.0")
    app.state.store = store
    app.state.blob_store = blob_store
    build_dir = (web_build_dir or WEB_BUILD_DIR).resolve()

    @app.get("/health")
    def health() -> dict[str, str]:
        """Liveness probe — confirms the backend is up."""
        return {"status": "ok"}

    # Everything data-bearing is gated (Phase 4α). The static SPA shell below is
    # deliberately public — no data in it, and the PWA service worker must be able
    # to precache it without credentials. Auth is disabled entirely when
    # RCM_AUTH_PASSWORD is unset (local dev).
    api = APIRouter(prefix="/api", dependencies=[Depends(auth.require_auth)])

    @api.post("/auth/login", status_code=204)
    def auth_login(request: Request, body: LoginRequest, response: Response):
        auth.login(request, body.password, response)

    @api.post("/auth/logout", status_code=204)
    def auth_logout(response: Response):
        auth.logout(response)

    @api.get("/auth/me")
    def auth_me(request: Request):
        return auth.status(request)

    @api.get("/recipes", response_model=list[RecipeSummary])
    def list_recipes(store: StoreDep, category: str | None = None, tag: str | None = None):
        return [RecipeSummary.from_stored(s) for s in store.list(category=category, tag=tag)]

    @api.get("/search", response_model=list[RecipeSummary])
    def search_recipes(store: StoreDep, q: str):
        return [RecipeSummary.from_stored(s) for s in store.search(q)]

    @api.get("/recipes/{recipe_id}", response_model=RecipeDetail)
    def get_recipe(store: StoreDep, recipe_id: str):
        stored = store.get(recipe_id)
        if stored is None:
            raise HTTPException(status_code=404, detail="recipe not found")
        return RecipeDetail.from_stored(stored)

    @api.post("/recipes", response_model=RecipeDetail, status_code=201)
    def create_recipe(store: StoreDep, body: RecipeCreate):
        recipe = _validated_recipe(body.markdown)
        rel_path = derive_rel_path(recipe, body.category)
        # Provenance URL is canonical in the markdown frontmatter (importers write
        # it there); surface it onto the queryable DB column at create time.
        source_url = recipe.meta.get("source_url") or None
        stored = store.create(
            body.markdown, source=body.source, rel_path=rel_path, source_url=source_url
        )
        return RecipeDetail.from_stored(stored)

    @api.put("/recipes/{recipe_id}", response_model=RecipeDetail)
    def update_recipe(store: StoreDep, recipe_id: str, body: RecipeUpdate):
        _validated_recipe(body.markdown)
        updated = store.update(recipe_id, markdown=body.markdown)
        if updated is None:
            raise HTTPException(status_code=404, detail="recipe not found")
        return RecipeDetail.from_stored(updated)

    @api.delete("/recipes/{recipe_id}", status_code=204)
    def delete_recipe(store: StoreDep, blobs: BlobStoreDep, recipe_id: str):
        recipe = store.get(recipe_id)
        if recipe is None:
            raise HTTPException(status_code=404, detail="recipe not found")
        refs = recipe.images  # capture before deletion to clean up the blobs
        store.delete(recipe_id)
        for ref in refs:
            blobs.delete(ref)

    @api.post("/recipes/{recipe_id}/images", response_model=RecipeDetail)
    async def attach_image(store: StoreDep, blobs: BlobStoreDep, recipe_id: str, file: UploadFile):
        """Attach an uploaded image to a recipe (§3.E.1). Returns the updated detail."""
        if file.content_type not in IMAGE_TYPES:
            raise HTTPException(status_code=415, detail="unsupported image type")
        data = await file.read()
        if len(data) > MAX_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="image too large")
        recipe = store.get(recipe_id)
        if recipe is None:
            raise HTTPException(status_code=404, detail="recipe not found")
        ref = blobs.put(data, file.content_type)
        updated = store.update(recipe_id, images=[*recipe.images, ref])
        return RecipeDetail.from_stored(updated)

    @api.delete("/recipes/{recipe_id}/images/{ref}", status_code=204)
    def detach_image(store: StoreDep, blobs: BlobStoreDep, recipe_id: str, ref: str):
        recipe = store.get(recipe_id)
        if recipe is None or ref not in recipe.images:
            raise HTTPException(status_code=404, detail="image not found")
        store.update(recipe_id, images=[r for r in recipe.images if r != ref])
        blobs.delete(ref)

    @api.get("/images/{ref}")
    def serve_image(blobs: BlobStoreDep, ref: str):
        """Serve an image blob by ref. Ref shape is validated (no path traversal)."""
        try:
            path = blobs.path(ref)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="image not found") from exc
        if not path.exists():
            raise HTTPException(status_code=404, detail="image not found")
        return FileResponse(path, media_type=blobs.content_type(ref))

    @api.get("/import/capabilities", response_model=ImportCapabilities)
    def import_capabilities():
        """What smart import can offer right now. The frontend gates the
        LLM-only entries (photo, paste) on this.

        Two separate answers, because the server can't see the caller's browser:
        `llm_extraction` is what it can do unaided, `byok` is whether it will use
        a key the caller supplies. The client combines them —
        `llm_extraction || (byok && hasLocalKey())`.
        """
        config = load_llm_config()
        return ImportCapabilities(
            llm_extraction=extraction_available(config),
            byok=byok_accepted(config),
        )

    @api.post("/import/photo", response_model=ImportDraft)
    async def import_from_photo(file: UploadFile, extractor: ExtractorDep):
        """Turn an uploaded image into an unsaved markdown draft via the §D.1
        vision path. LLM-only — no structural fallback. Image is discarded after."""
        if file.content_type not in IMAGE_TYPES:
            raise HTTPException(status_code=415, detail="unsupported image type")
        data = await file.read()
        if len(data) > MAX_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="image too large")
        try:
            # Blocking HTTP call to the model — offload off the event loop.
            markdown = await run_in_threadpool(
                import_photo, data, file.content_type, extractor_factory=extractor
            )
            return ImportDraft(markdown=markdown)
        except ImportUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @api.post("/import/website", response_model=ImportDraft)
    def import_from_website(body: WebsiteImportRequest, extractor: ExtractorDep):
        """Turn a URL into an unsaved markdown draft. Structural parse first,
        LLM fallback second — see _app/web_import. Nothing is persisted."""
        if not body.url.strip():
            raise HTTPException(status_code=422, detail="url is empty")
        try:
            return ImportDraft(markdown=import_website(body.url, extractor_factory=extractor))
        except UnsafeURL as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FetchError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except ImportUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @api.post("/import/social", response_model=ImportDraft)
    def import_from_social(body: SocialImportRequest, extractor: ExtractorDep):
        """Turn pasted caption/post text into an unsaved markdown draft via the
        §D.1 text path. Paste-only, LLM-only — no fetch, no fallback.

        `source_url` is optional provenance for the blocked-site handoff: when a
        URL import fails on bot mitigation the user pastes the page text here,
        and the recipe should still record where it came from."""
        if not body.text.strip():
            raise HTTPException(status_code=422, detail="text is empty")
        try:
            return ImportDraft(
                markdown=import_social(
                    body.text,
                    source_url=body.source_url,
                    extractor_factory=extractor,
                )
            )
        except ImportUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @api.get("/recipes/{recipe_id}/card.pdf")
    def recipe_card_pdf(store: StoreDep, recipe_id: str):
        return _build_pdf_response(store, recipe_id, make_cards_pdf.build_pdf, "_4x6")

    @api.get("/recipes/{recipe_id}/card-landscape.pdf")
    def recipe_card_landscape_pdf(store: StoreDep, recipe_id: str):
        return _build_pdf_response(
            store,
            recipe_id,
            lambda r, p: make_cards_pdf.build_pdf(r, p, landscape=True),
            "_4x6_landscape",
        )

    @api.get("/recipes/{recipe_id}/letter.pdf")
    def recipe_letter_pdf(store: StoreDep, recipe_id: str):
        return _build_pdf_response(store, recipe_id, make_full_pdf.build_pdf, "_full")

    app.include_router(api)
    _mount_spa(app, build_dir)
    return app


def _mount_spa(app: FastAPI, build_dir: Path) -> None:
    """Serve the built SvelteKit SPA, falling back to index.html for client routes."""
    if not build_dir.is_dir():
        return  # frontend not built — API-only mode

    index = build_dir / "index.html"

    @app.get("/{full_path:path}")
    def spa(full_path: str):
        # Unknown /api paths are a 404, not the SPA shell.
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="not found")
        candidate = (build_dir / full_path).resolve()
        if full_path and candidate.is_file() and build_dir in candidate.parents:
            return FileResponse(candidate)
        return FileResponse(index)


app = create_app()
