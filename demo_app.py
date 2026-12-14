"""demo_app.py — read-only, multi-tenant DEMO backend (synthetic data only).

Separate from api.py: it must never import api, database, ftp_server, watcher
or requests. There is no payment, purchase, basket, download, upload or
original-serving route here, and original/preview file paths and content
hashes are never serialised.

Run locally only:
    DEMO_DATA_DIR=... uvicorn demo_app:app --host 127.0.0.1 --port 8110
"""

from __future__ import annotations

import hmac
import logging
import os
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

import demo_store
import demo_tenants

log = logging.getLogger("demo_app")

NOT_FOUND = "Not found"
OPERATOR_ROLE = "Operator"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Refuses to start without a safe DEMO_DATA_DIR (raises DemoConfigError).
    demo_store.data_root()
    _cors_origins()  # re-check the environment at startup (refuses '*')
    for tenant in demo_tenants.list_tenants():
        demo_store.init_tenant(tenant.slug)
    yield


app = FastAPI(
    title="Demo media archive (synthetic)",
    version="0.1.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


def _cors_origins() -> list[str]:
    """Allowed browser origins. A wildcard is refused outright: the operator
    surface must never be reachable from arbitrary web origins."""
    raw = os.environ.get("DEMO_CORS_ORIGINS", "http://localhost:3000")
    origins = [o.strip() for o in raw.split(",") if o.strip()]
    if any("*" in o for o in origins):
        raise demo_store.DemoConfigError("DEMO_CORS_ORIGINS must not contain '*'")
    return origins


app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=[],
)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    # JSON (incl. errors) is never cached; previews set their own no-cache.
    response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.exception_handler(demo_store.DemoConfigError)
async def _config_error(_request: Request, _exc: demo_store.DemoConfigError):
    # Never echo the configured path.
    return JSONResponse({"detail": "Demo backend is not configured"}, status_code=503)


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail=NOT_FOUND)


# ── Dependencies ─────────────────────────────────────────────────────

def tenant_dep(tenant: str) -> str:
    """Allow-list check; runs before any filesystem access."""
    if demo_tenants.get_tenant(tenant) is None:
        raise _not_found()
    return tenant


def operator_dep(tenant: str = Depends(tenant_dep),
                 x_operator_key: str | None = Header(default=None)) -> str:
    key = os.environ.get("DEMO_OPERATOR_KEY", "")
    if not key:
        raise _not_found()  # operator surface disabled
    if x_operator_key is None or not hmac.compare_digest(
        x_operator_key.encode("utf-8"), key.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return tenant


# ── Public routes ────────────────────────────────────────────────────

@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready():
    """Readiness: every tenant DB is present, safe, readable and has the
    required schema. The body never carries counts, data or paths; the reason
    is logged server-side only."""
    try:
        demo_store.check_ready()
    except Exception as exc:  # noqa: BLE001 - any failure means "not ready"
        log.warning("demo backend not ready: %s", exc if isinstance(exc, demo_store.DemoConfigError)
                    else type(exc).__name__)
        return JSONResponse({"status": "unavailable"}, status_code=503,
                            headers={"Cache-Control": "no-store"})
    return JSONResponse({"status": "ready"}, headers={"Cache-Control": "no-store"})


@app.get("/demo/tenants")
def tenants():
    return {"tenants": [t.public_profile() for t in demo_tenants.list_tenants()]}


@app.get("/demo/{tenant}/home")
def home(tenant: str = Depends(tenant_dep)):
    return {
        "tenant": tenant,
        "profile": demo_tenants.get_tenant(tenant).public_profile(),
        "stats": demo_store.stats(tenant),
        "photographers": demo_store.list_photographers(tenant),
        "events": demo_store.list_events(tenant),
    }


@app.get("/demo/{tenant}/events")
def events(tenant: str = Depends(tenant_dep)):
    return {"tenant": tenant, "events": demo_store.list_events(tenant)}


@app.get("/demo/{tenant}/events/{slug}")
def event_detail(slug: str, tenant: str = Depends(tenant_dep)):
    found = demo_store.get_event(tenant, slug, operator=False)
    if found is None:
        raise _not_found()
    return found


@app.get("/demo/{tenant}/search")
def search(
    tenant: str = Depends(tenant_dep),
    q: str | None = Query(default=None, max_length=200),
    team: str | None = Query(default=None, max_length=100),
    event: str | None = Query(default=None, max_length=200),
    date_from: str | None = Query(default=None, max_length=10),
    date_to: str | None = Query(default=None, max_length=10),
    photographer: str | None = Query(default=None, max_length=100),
):
    try:
        results = demo_store.search(
            tenant, q, team, event, date_from, date_to, photographer, operator=False
        )
    except ValueError:
        raise HTTPException(status_code=422, detail="Dates must be YYYY-MM-DD")
    return {"tenant": tenant, "count": len(results), "results": results}


@app.get("/demo/{tenant}/photos/{photo_id}")
def photo(photo_id: str, tenant: str = Depends(tenant_dep)):
    found = demo_store.get_photo(tenant, photo_id, operator=False)
    if found is None:
        raise _not_found()
    return found


@app.get("/demo/{tenant}/photos/{photo_id}/preview")
def photo_preview(photo_id: str, tenant: str = Depends(tenant_dep)):
    path = demo_store.get_preview_file(tenant, photo_id, operator=False)
    if path is None:
        raise _not_found()
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "no-cache",  # revalidate every time (ETag/Last-Modified)
            "X-Robots-Tag": "noindex, nofollow",
        },
    )


@app.get("/demo/{tenant}/photos/{photo_id}/history")
def photo_history(photo_id: str, tenant: str = Depends(tenant_dep)):
    events_ = demo_store.list_audit(tenant, photo_id, operator=False)
    if events_ is None:
        raise _not_found()
    return {"photo_id": int(photo_id), "history": events_}


# ── Operator routes (disabled unless DEMO_OPERATOR_KEY is set) ───────

class StateChange(BaseModel):
    publication_state: Literal["private", "published"]
    do_not_publish: bool


@app.get("/demo/{tenant}/operator/photos")
def operator_photos(tenant: str = Depends(operator_dep)):
    return {"tenant": tenant, "photos": demo_store.list_operator_photos(tenant)}


@app.get("/demo/{tenant}/operator/photos/{photo_id}/preview")
def operator_preview(photo_id: str, tenant: str = Depends(operator_dep)):
    path = demo_store.get_preview_file(tenant, photo_id, operator=True)
    if path is None:
        raise _not_found()
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"},
    )


@app.post("/demo/{tenant}/operator/photos/{photo_id}/state")
def operator_set_state(photo_id: str, body: StateChange, tenant: str = Depends(operator_dep)):
    if not demo_store.set_state(
        tenant, photo_id, body.publication_state, body.do_not_publish, OPERATOR_ROLE
    ):
        raise _not_found()
    return demo_store.get_photo(tenant, photo_id, operator=True)
