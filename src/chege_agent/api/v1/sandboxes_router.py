"""Sandbox lifecycle management & persistent audit log API (/api/v1/sandboxes).

Strictly scoped to Chege-managed sandbox containers (`<prefix>-<slug>`) and
derived project images (`<prefix>-img-<slug>:latest`). Never touches the
web server container, docker-socket-proxy, or unrelated host containers.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlmodel import Session, select

from chege_agent.api.v1.runs_router import get_run_manager
from chege_agent.core.config import Settings, get_settings
from chege_agent.core.logging import get_logger
from chege_agent.db.database import get_db_session
from chege_agent.db.models import Project, SandboxEvent
from chege_agent.sandbox.docker import (
    DockerSandbox,
    DockerSandboxError,
    SANDBOX_BASE_IMAGE_PRESETS,
    record_sandbox_event,
)

router = APIRouter(prefix="/sandboxes", tags=["sandboxes"])
logger = get_logger("api.sandboxes")


def _project_base_image(project: Project | None, settings: Settings) -> str:
    if project and project.settings_json:
        try:
            cfg = json.loads(project.settings_json)
            if isinstance(cfg, dict) and cfg.get("sandbox_base_image"):
                return str(cfg["sandbox_base_image"]).strip() or settings.default_sandbox_image
        except Exception:
            pass
    return settings.default_sandbox_image


def _resolve_project(project_slug: str, db: Session) -> tuple[str, Project | None]:
    """Resolve `project_slug` (exact first, then case-insensitive for lowercased Docker tags)."""
    proj = db.exec(select(Project).where(Project.slug == project_slug)).first()
    if proj:
        return proj.slug, proj
    target_lc = (project_slug or "").lower()
    for candidate in db.exec(select(Project)).all():
        if candidate.slug.lower() == target_lc:
            return candidate.slug, candidate
    return project_slug, None


def _make_sandbox(project_slug: str, settings: Settings, db: Session) -> DockerSandbox:
    canonical_slug, project = _resolve_project(project_slug, db)
    base_image = _project_base_image(project, settings)
    return DockerSandbox(
        workspace_root=settings.project_root(canonical_slug),
        project_slug=canonical_slug,
        image=base_image,
        docker_host=settings.docker_socket_proxy,
        container_prefix=settings.sandbox_container_prefix,
        host_workspace_root=settings.host_project_root(canonical_slug),
    )


def _get_docker_client(settings: Settings):
    import docker

    if not settings.docker_socket_proxy or settings.docker_socket_proxy == "env":
        client = docker.from_env(timeout=15)
    else:
        client = docker.DockerClient(base_url=settings.docker_socket_proxy, timeout=15)
    client.ping()
    return client


@router.get("")
def list_sandboxes(
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db_session),
):
    """List live Chege-managed sandbox containers, derived project images, and presets."""
    projects = db.exec(select(Project).order_by(Project.created_at.desc())).all()
    project_map = {p.slug: p for p in projects}
    run_mgr = get_run_manager(settings=settings)

    containers_out: list[dict[str, Any]] = []
    images_out: list[dict[str, Any]] = []
    docker_ok = False
    docker_error: str | None = None

    c_prefix = f"{settings.sandbox_container_prefix}-"
    img_prefix = f"{settings.sandbox_container_prefix}-img-"

    if settings.sandbox_backend == "docker":
        try:
            client = _get_docker_client(settings)
            docker_ok = True

            for c in client.containers.list(all=True):
                name = (c.name or "").lstrip("/")
                if not name.startswith(c_prefix):
                    continue
                slug = name[len(c_prefix):]
                proj = project_map.get(slug)
                attrs = getattr(c, "attrs", {}) or {}
                cfg = attrs.get("Config", {}) or {}
                containers_out.append({
                    "id": c.short_id,
                    "name": name,
                    "project_slug": slug,
                    "project_exists": proj is not None,
                    "base_image": _project_base_image(proj, settings),
                    "image": cfg.get("Image") or "",
                    "status": c.status,
                    "created_at": attrs.get("Created") or "",
                    "active_run": run_mgr.has_active_run_for_project(slug),
                })

            project_map_lc = {p.slug.lower(): p.slug for p in projects}
            for img in client.images.list():
                for tag in (img.tags or []):
                    if not tag.startswith(img_prefix):
                        continue
                    slug_part = tag[len(img_prefix):].split(":", 1)[0]
                    canonical_slug = project_map_lc.get(slug_part.lower(), slug_part)
                    attrs = getattr(img, "attrs", {}) or {}
                    images_out.append({
                        "id": img.short_id,
                        "tag": tag,
                        "project_slug": canonical_slug,
                        "size_bytes": int(attrs.get("Size") or 0),
                        "created_at": attrs.get("Created") or "",
                    })
        except Exception as exc:
            docker_error = str(exc)

    return {
        "backend": settings.sandbox_backend,
        "docker_ok": docker_ok,
        "docker_error": docker_error,
        "idle_ttl_minutes": settings.sandbox_idle_ttl_minutes,
        "default_image": settings.default_sandbox_image,
        "presets": SANDBOX_BASE_IMAGE_PRESETS,
        "containers": containers_out,
        "images": images_out,
    }


@router.get("/events")
def list_sandbox_events(
    project_slug: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db_session),
):
    """Return persistent chronological history of sandbox containers and images."""
    stmt = select(SandboxEvent)
    if project_slug:
        stmt = stmt.where(SandboxEvent.project_slug == project_slug)
    rows = db.exec(stmt.order_by(SandboxEvent.created_at.desc()).limit(limit)).all()
    events = []
    for r in rows:
        item = r.model_dump()
        try:
            item["packages"] = json.loads(r.packages_json) if r.packages_json else []
        except Exception:
            item["packages"] = []
        events.append(item)
    return {"events": events}


@router.delete("/containers/{project_slug}")
async def delete_sandbox_container(
    project_slug: str,
    force: bool = Query(default=False),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db_session),
):
    """Stop and remove a project's sandbox container (preserving its derived image)."""
    if settings.sandbox_backend != "docker":
        raise HTTPException(status_code=400, detail="Docker sandbox backend is not enabled.")
    run_mgr = get_run_manager(settings=settings)
    if not force and run_mgr.has_active_run_for_project(project_slug):
        raise HTTPException(
            status_code=409,
            detail=f"Project '{project_slug}' has an active run. Cancel it first or pass force=true.",
        )
    sandbox = _make_sandbox(project_slug, settings, db)
    try:
        removed = await asyncio.to_thread(sandbox.remove_container, reason="Deleted from Sandboxes UI")
    except DockerSandboxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"status": "deleted" if removed else "not_found", "project_slug": project_slug, "removed": removed}


@router.delete("/images/{project_slug}")
async def delete_sandbox_image(
    project_slug: str,
    force: bool = Query(default=False),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db_session),
):
    """Remove a project's sandbox container AND derived image (clean reset to base image)."""
    if settings.sandbox_backend != "docker":
        raise HTTPException(status_code=400, detail="Docker sandbox backend is not enabled.")
    run_mgr = get_run_manager(settings=settings)
    if not force and run_mgr.has_active_run_for_project(project_slug):
        raise HTTPException(
            status_code=409,
            detail=f"Project '{project_slug}' has an active run. Cancel it first or pass force=true.",
        )
    sandbox = _make_sandbox(project_slug, settings, db)
    try:
        res = await asyncio.to_thread(sandbox.remove_image, reason="Reset image from Sandboxes UI")
    except DockerSandboxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"status": "deleted", "project_slug": project_slug, **res}


@router.post("/recreate/{project_slug}")
async def recreate_sandbox_container(
    project_slug: str,
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db_session),
):
    """Immediately spin up a fresh hardened sandbox container for `project_slug`."""
    if settings.sandbox_backend != "docker":
        raise HTTPException(status_code=400, detail="Docker sandbox backend is not enabled.")
    project = db.exec(select(Project).where(Project.slug == project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail=f"Project '{project_slug}' not found.")
    run_mgr = get_run_manager(settings=settings)
    if run_mgr.has_active_run_for_project(project_slug):
        raise HTTPException(
            status_code=409,
            detail=f"Project '{project_slug}' has an active run. Cancel it before recreating the sandbox.",
        )
    sandbox = _make_sandbox(project_slug, settings, db)
    try:
        name = await asyncio.to_thread(sandbox.recreate_container, reason="Recreated from Sandboxes UI")
    except DockerSandboxError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"status": "recreated", "project_slug": project_slug, "container_name": name}


@router.post("/prune")
async def prune_unused_sandboxes(
    settings: Settings = Depends(get_settings),
):
    """Remove stopped Chege sandbox containers and dangling untagged image layers."""
    if settings.sandbox_backend != "docker":
        raise HTTPException(status_code=400, detail="Docker sandbox backend is not enabled.")

    def _prune() -> dict[str, int]:
        client = _get_docker_client(settings)
        c_prefix = f"{settings.sandbox_container_prefix}-"
        removed_containers = 0
        for c in client.containers.list(all=True):
            name = (c.name or "").lstrip("/")
            if name.startswith(c_prefix) and c.status != "running":
                try:
                    c.remove(force=True)
                    removed_containers += 1
                except Exception:
                    pass
        pruned_imgs = client.images.prune(filters={"dangling": True}) or {}
        deleted_layers = len(pruned_imgs.get("ImagesDeleted") or [])
        reclaimed_bytes = int(pruned_imgs.get("SpaceReclaimed") or 0)
        record_sandbox_event(
            project_slug="_system",
            action="sandbox.pruned",
            status="ok",
            details=f"Removed {removed_containers} stopped sandbox container(s) and {deleted_layers} dangling layer(s) ({reclaimed_bytes} bytes reclaimed)",
        )
        return {
            "removed_containers": removed_containers,
            "removed_dangling_layers": deleted_layers,
            "reclaimed_bytes": reclaimed_bytes,
        }

    try:
        res = await asyncio.to_thread(_prune)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Could not prune sandboxes: {exc}")
    return {"status": "pruned", **res}
