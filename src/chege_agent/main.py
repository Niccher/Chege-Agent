import asyncio
from contextlib import asynccontextmanager
import time
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from chege_agent.api.v1 import api_v1_router
from chege_agent.core.config import get_settings
from chege_agent.core.logging import configure_logging, get_logger
from chege_agent.db.database import get_db_engine, init_db
from chege_agent.version import __version__, get_build_info

logger = get_logger("main")


def _mark_orphaned_runs_interrupted() -> int:
    """Mark runs left in 'running' state after a server crash/restart as 'interrupted'."""
    from sqlmodel import Session, select
    from chege_agent.db.models import Run, utc_now

    count = 0
    try:
        with Session(get_db_engine()) as db:
            orphans = db.exec(select(Run).where(Run.status == "running")).all()
            for run in orphans:
                run.status = "interrupted"
                run.completed_at = utc_now()
                db.add(run)
                count += 1
            if count:
                db.commit()
    except Exception as exc:
        logger.debug(f"Skipping startup orphan run sweep: {exc}")
        return 0
    return count


async def _idle_sandbox_reaper_loop() -> None:
    """Periodically stop & remove idle sandbox containers (preserving derived images)."""
    while True:
        await asyncio.sleep(600)
        try:
            settings = get_settings()
            ttl_min = int(getattr(settings, "sandbox_idle_ttl_minutes", 0) or 0)
            if settings.sandbox_backend != "docker" or ttl_min <= 0:
                continue
            from chege_agent.api.v1.runs_router import get_run_manager
            from chege_agent.sandbox.docker import DockerSandbox, get_project_last_used

            run_mgr = get_run_manager(settings=settings)
            cutoff = time.monotonic() - (ttl_min * 60)
            import docker
            client = (
                docker.from_env(timeout=15)
                if not settings.docker_socket_proxy or settings.docker_socket_proxy == "env"
                else docker.DockerClient(base_url=settings.docker_socket_proxy, timeout=15)
            )
            c_prefix = f"{settings.sandbox_container_prefix}-"
            for c in await asyncio.to_thread(client.containers.list, all=True):
                name = (c.name or "").lstrip("/")
                if not name.startswith(c_prefix):
                    continue
                slug = name[len(c_prefix):]
                if run_mgr.has_active_run_for_project(slug):
                    continue
                last_used = get_project_last_used(slug)
                is_idle = False
                if last_used is not None:
                    is_idle = last_used < cutoff
                else:
                    # Fallback after server restart: inspect container StartedAt / Created timestamp
                    try:
                        from datetime import datetime, timezone
                        attrs = getattr(c, "attrs", {}) or {}
                        ts_raw = (attrs.get("State") or {}).get("StartedAt") or attrs.get("Created") or ""
                        if ts_raw and not str(ts_raw).startswith("0001-01-01"):
                            ts_norm = str(ts_raw).replace("Z", "+00:00")
                            if "." in ts_norm:
                                head, rest = ts_norm.split(".", 1)
                                tz_idx = max(rest.find("+"), rest.find("-"))
                                frac = rest[:tz_idx][:6] if tz_idx != -1 else rest[:6]
                                tz = rest[tz_idx:] if tz_idx != -1 else "+00:00"
                                ts_norm = f"{head}.{frac}{tz}"
                            dt = datetime.fromisoformat(ts_norm)
                            age_sec = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds()
                            is_idle = age_sec >= (ttl_min * 60)
                    except Exception:
                        is_idle = False
                if is_idle:
                    sbx = DockerSandbox(
                        workspace_root=settings.project_root(slug),
                        project_slug=slug,
                        image=settings.default_sandbox_image,
                        docker_host=settings.docker_socket_proxy,
                        container_prefix=settings.sandbox_container_prefix,
                        host_workspace_root=settings.host_project_root(slug),
                    )
                    await asyncio.to_thread(
                        sbx.remove_container,
                        reason=f"Reaped after {ttl_min}m idle (derived image preserved)",
                        action="container.reaped",
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug(f"Idle sandbox reaper pass skipped: {exc}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: configure logging, initialize database, sweep orphaned runs, connect MCP servers
    configure_logging()
    logger.info("Starting Chege Agent harness...")
    init_db()
    interrupted = _mark_orphaned_runs_interrupted()
    if interrupted:
        logger.warning(f"Marked {interrupted} orphaned running run(s) as interrupted on startup.")
    from chege_agent.tools.mcp_manager import get_mcp_manager
    mcp_mgr = get_mcp_manager()
    await mcp_mgr.startup()
    reaper_task = asyncio.create_task(_idle_sandbox_reaper_loop())
    yield
    # Shutdown
    reaper_task.cancel()
    try:
        await reaper_task
    except asyncio.CancelledError:
        pass
    await mcp_mgr.shutdown()
    logger.info("Shutting down Chege Agent harness.")


def create_app() -> FastAPI:
    """Application factory for Chege Agent (ENG-01)."""
    settings = get_settings()

    app = FastAPI(
        title="Chege Agent API",
        version=__version__,
        openapi_url="/api/v1/openapi.json",
        # Docs are registered manually below so Swagger UI uses our local
        # favicon instead of the cross-origin FastAPI one (blocked by CSP).
        docs_url=None,
        redoc_url="/redoc",
        lifespan=lifespan,
    )

    # Restrictive CORS (SEC-03)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    # Security Headers Middleware (SEC-06)
    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        # Prevent stale cached UI across Docker rebuilds: HTML pages must never
        # be served from browser cache; assets revalidate via ETag/304.
        ct = response.headers.get("content-type", "")
        if "text/html" in ct:
            response.headers["Cache-Control"] = "no-store, max-age=0"
        else:
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        # Content Security Policy (SEC-06)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
            "font-src 'self' https://cdn.jsdelivr.net; "
            "img-src 'self' data:; "
            "connect-src 'self' ws: wss:;"
        )
        return response

    # Health & Readiness probes (ENG-07)
    @app.get("/healthz", tags=["health"])
    def healthz():
        return {"status": "ok", **get_build_info()}

    @app.get("/readyz", tags=["health"])
    def readyz(response: Response):
        from sqlalchemy import text
        from chege_agent.db.database import get_db_engine
        try:
            with get_db_engine().connect() as conn:
                conn.execute(text("SELECT 1"))
            return {"status": "ready"}
        except Exception as exc:
            response.status_code = 503
            return {"status": "not_ready", "detail": str(exc)}

    @app.get("/docs", include_in_schema=False, tags=["ui"])
    def swagger_docs():
        # Local favicon avoids the CSP img-src violation from FastAPI's
        # default https://fastapi.tiangolo.com/img/favicon.png.
        return get_swagger_ui_html(
            openapi_url=app.openapi_url,
            title=app.title + " - Swagger UI",
            swagger_favicon_url="/assets/chege.svg",
            swagger_ui_parameters={"deepLinking": True, "persistAuthorization": False},
        )

    # Only the canonical v1 API is exposed. No legacy /api aliases.
    app.include_router(api_v1_router)

    # Static UI: real pages for landing, playground and documentation.
    webui_dir = settings.base_dir / "webui"
    if (webui_dir / "index.html").exists():
        app.mount("/assets", StaticFiles(directory=str(webui_dir / "assets")), name="ui-assets")

        ui_pages = {
            "/": "index.html",
            "/app": "app.html",
            "/guide": "guide.html",
            "/setup": "setup.html",
            "/settings": "settings.html",
            "/tools": "tools.html",
            "/notifications": "notifications.html",
            "/models": "models.html",
            "/api": "api.html",
            "/security": "security.html",
            "/status": "status.html",
        }

        def make_page(filename: str):
            def page():
                return FileResponse(str(webui_dir / filename))
            return page

        for route_path, filename in ui_pages.items():
            app.add_api_route(
                route_path, make_page(filename), methods=["GET"],
                include_in_schema=False, tags=["ui"],
            )

        @app.get("/app/c/{session_id}", include_in_schema=False, tags=["ui"])
        def app_session_page(session_id: str):
            return FileResponse(str(webui_dir / "app.html"))

        @app.get("/app/p/{project_slug}", include_in_schema=False, tags=["ui"])
        def app_project_page(project_slug: str):
            return FileResponse(str(webui_dir / "app.html"))

    # Optional pre-built frontend remains a fallback for unmatched paths.
    frontend_dist = settings.base_dir / "frontend" / "dist"
    if frontend_dist.exists():
        app.mount("/", StaticFiles(directory=str(frontend_dist), html=True), name="frontend")

    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn
    settings = get_settings()
    uvicorn.run("chege_agent.main:app", host=settings.host, port=settings.port, reload=True)
