from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.config import get_settings
from app.metrics import PrometheusMiddleware, package_version, set_build_info
from app.routers import admin, auth, catalog, playthroughs, scenarios, stats
from app.services.limits import LLMBudgetExceeded


def _operation_id(route: APIRoute) -> str:
    """Route names as operation ids, so generated clients (Swift/TS) get clean method
    names; a snapshot test asserts they stay unique."""
    return route.name


app = FastAPI(title="CYOA Scenario Platform", generate_unique_id_function=_operation_id)
app.add_middleware(PrometheusMiddleware)

app.include_router(auth.router)
app.include_router(scenarios.router)
app.include_router(catalog.router)
app.include_router(playthroughs.router)
app.include_router(stats.router)
app.include_router(admin.router)


@app.exception_handler(LLMBudgetExceeded)
async def llm_budget_exceeded(request: Request, exc: LLMBudgetExceeded) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={"detail": "the AI has reached its limit for today — try again tomorrow"},
    )


@app.get("/api/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    """Cheap, unauthenticated pull endpoint for vmagent."""
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


settings = get_settings()
set_build_info(settings.application_version or package_version(), settings.git_sha)


def mount_spa(app: FastAPI, static_dir: str) -> None:
    """Serve the built SPA: real files as themselves, every other path as index.html."""
    root = Path(static_dir).resolve()
    assets = root / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str) -> FileResponse:
        # `path` is the visitor's: "//etc/passwd" arrives as "/etc/passwd", and joining an
        # absolute path discards root. Only serve what still resolves inside it.
        try:
            candidate = (root / path).resolve()
            servable = candidate.is_relative_to(root) and candidate.is_file()
        except (OSError, ValueError):  # over-long names, embedded null bytes
            servable = False
        return FileResponse(candidate if servable else root / "index.html")


# In production the built SPA is baked into the image and served by FastAPI so a single
# container deploys to k3s. In dev, vite serves the frontend and proxies /api here.
if settings.static_dir and Path(settings.static_dir).is_dir():
    mount_spa(app, settings.static_dir)
