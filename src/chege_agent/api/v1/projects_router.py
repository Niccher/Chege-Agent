import shutil

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlmodel import Session, select
from chege_agent.core.config import Settings, get_settings
from chege_agent.core.logging import get_logger
from chege_agent.db.cascade import (
    delete_project_records,
    has_active_runs,
    run_ids_for_sessions,
    session_ids_for_project,
)
from chege_agent.db.database import get_db_session
from chege_agent.db.models import ApprovalPolicy, Project, Session as DBSession
from chege_agent.security.paths import sanitize_project_name
from chege_agent.tools.registry import get_tool_registry

router = APIRouter(prefix="/projects", tags=["projects"])
logger = get_logger("api.projects")

_VALID_POLICY_ACTIONS = {"allow", "ask", "deny"}


class CreateProjectRequest(BaseModel):
    name: str = Field(description="Display name for project")
    goal: str = Field(default="")
    stack: str = Field(default="")
    notes: str = Field(default="")
    sandbox_base_image: str | None = Field(
        default=None,
        description="Optional Docker base image for this project's sandbox (e.g. fedora:41, rockylinux:9, alpine:3.21).",
    )


class UpdateBrainRequest(BaseModel):
    goal: str = Field(default="")
    stack: str = Field(default="")
    notes: str = Field(default="")


class UpsertPolicyRequest(BaseModel):
    action: str = Field(description="Policy action: 'allow', 'ask', or 'deny'")


class UpdateProjectSettingsRequest(BaseModel):
    verify_command: str | None = Field(
        default=None,
        description="Optional shell command run in the project sandbox after edits (e.g. 'pytest -q'). Empty string clears it.",
    )
    verify_max_retries: int | None = Field(
        default=None,
        description="Maximum auto-verify fix attempts per run (1-3).",
    )
    sandbox_base_image: str | None = Field(
        default=None,
        description="Optional per-project Docker sandbox base image (empty string resets to default).",
    )


@router.get("")
def list_projects(db: Session = Depends(get_db_session)):
    projects = db.exec(select(Project).order_by(Project.created_at.desc())).all()
    return {"projects": [p.model_dump() for p in projects]}


@router.post("", status_code=status.HTTP_201_CREATED)
def create_project(
    request: CreateProjectRequest,
    response: Response,
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
):
    try:
        slug = sanitize_project_name(request.name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    existing = db.exec(select(Project).where(Project.slug == slug)).first()
    if existing:
        raise HTTPException(status_code=409, detail=f"Project '{slug}' already exists.")

    # Prepare the workspace first so a DB failure cannot leave a project row
    # pointing at a directory that does not exist (and vice versa).
    import shutil
    import subprocess
    work_dir = settings.project_root(slug)
    created_dir = False
    try:
        if not work_dir.exists():
            work_dir.mkdir(parents=True, exist_ok=True)
            created_dir = True
        git_dir = work_dir / ".git"
        if not git_dir.exists():
            if shutil.which("git") is None:
                logger.warning("git binary not found; creating workspace '%s' without Git checkpoints.", slug)
            else:
                for argv in (
                    ["git", "init"],
                    ["git", "config", "user.name", "Chege Agent"],
                    ["git", "config", "user.email", "agent@chege.local"],
                    ["git", "commit", "--allow-empty", "-m", "Initial repository commit"],
                ):
                    subprocess.run(argv, cwd=work_dir, capture_output=True, check=True)

        initial_settings: dict[str, object] = {}
        if request.sandbox_base_image and request.sandbox_base_image.strip():
            from chege_agent.sandbox.docker import validate_base_image_name
            try:
                initial_settings["sandbox_base_image"] = validate_base_image_name(request.sandbox_base_image)
            except ValueError as ve:
                raise HTTPException(status_code=400, detail=str(ve))

        import json as _json
        project = Project(
            name=request.name.strip(),
            slug=slug,
            brain_goal=request.goal,
            brain_stack=request.stack,
            brain_notes=request.notes,
            settings_json=_json.dumps(initial_settings) if initial_settings else "{}",
        )
        db.add(project)
        db.commit()
        db.refresh(project)

        default_session = DBSession(project_id=project.id, title="Main Thread")
        db.add(default_session)
        db.commit()
    except subprocess.CalledProcessError as e:
        db.rollback()
        if created_dir:
            shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"Could not initialize project workspace: {e}")
    except Exception as e:
        db.rollback()
        if created_dir:
            shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"Could not create project: {e}")

    response.headers["Location"] = f"/api/v1/projects/{slug}"
    return {"project": project.model_dump(), "default_session_id": default_session.id}


@router.delete("/{project_slug}")
def delete_project(
    project_slug: str,
    confirm: str = Query(..., description="Type the exact project slug to confirm deletion"),
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
):
    """Permanently delete a project, its threads/runs and its workspace."""
    project = db.exec(select(Project).where(Project.slug == project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if confirm != project_slug:
        raise HTTPException(status_code=400, detail="Confirmation must match the project slug")

    session_ids = session_ids_for_project(db, project.id)
    run_ids = run_ids_for_sessions(db, session_ids)
    if has_active_runs(db, run_ids):
        raise HTTPException(
            status_code=409,
            detail="This project has an active run. Cancel it before deleting the project.",
        )

    stats = delete_project_records(db, project)
    removed_workspace = False
    workspace_error = None
    try:
        work_dir = settings.project_root(project_slug)
        if work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)
            removed_workspace = not work_dir.exists()
    except Exception as exc:
        # The DB deletion already committed; report the leftover workspace
        # instead of turning a successful data deletion into a 500.
        workspace_error = str(exc)
        logger.warning("Project %s deleted but workspace removal failed: %s", project_slug, exc)

    # Best-effort cleanup of the project's Docker sandbox container and derived image.
    sandbox_cleanup = {"container_removed": False, "image_removed": False}
    if settings.sandbox_backend == "docker":
        try:
            from chege_agent.sandbox.docker import DockerSandbox
            sbx = DockerSandbox(
                workspace_root=settings.project_root(project_slug),
                project_slug=project_slug,
                image=settings.default_sandbox_image,
                docker_host=settings.docker_socket_proxy,
                container_prefix=settings.sandbox_container_prefix,
                host_workspace_root=settings.host_project_root(project_slug),
            )
            sandbox_cleanup = sbx.remove_image(reason=f"Project '{project_slug}' deleted")
        except Exception as exc:
            logger.debug("Sandbox cleanup skipped for deleted project %s: %s", project_slug, exc)

    response = {
        "status": "deleted",
        "project_slug": project_slug,
        "deleted": stats,
        "workspace_removed": removed_workspace,
        "sandbox_cleanup": sandbox_cleanup,
    }
    if workspace_error:
        response["workspace_error"] = workspace_error
    return response


@router.get("/{project_slug}")
def get_project(project_slug: str, db: Session = Depends(get_db_session)):
    project = db.exec(select(Project).where(Project.slug == project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return {"project": project.model_dump()}


@router.post("/{project_slug}/brain")
def update_project_brain(
    project_slug: str,
    request: UpdateBrainRequest,
    db: Session = Depends(get_db_session),
):
    project = db.exec(select(Project).where(Project.slug == project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    project.brain_goal = request.goal
    project.brain_stack = request.stack
    project.brain_notes = request.notes
    db.add(project)
    db.commit()
    db.refresh(project)
    return {"status": "ok", "project": project.model_dump()}


@router.get("/{project_slug}/policies")
def list_project_policies(project_slug: str, db: Session = Depends(get_db_session)):
    """List per-project ApprovalPolicy overrides."""
    project = db.exec(select(Project).where(Project.slug == project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    rows = db.exec(
        select(ApprovalPolicy).where(ApprovalPolicy.project_id == project.id)
    ).all()
    return {"policies": [r.model_dump() for r in rows]}


@router.put("/{project_slug}/policies/{tool_name}")
def upsert_project_policy(
    project_slug: str,
    tool_name: str,
    request: UpsertPolicyRequest,
    db: Session = Depends(get_db_session),
):
    """Create or update a per-project ApprovalPolicy for a registered tool."""
    project = db.exec(select(Project).where(Project.slug == project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    tool = get_tool_registry().get(tool_name)
    if not tool:
        raise HTTPException(status_code=400, detail=f"Unknown tool: {tool_name}")
    action = (request.action or "").strip().lower()
    if action not in _VALID_POLICY_ACTIONS:
        raise HTTPException(status_code=400, detail="action must be 'allow', 'ask', or 'deny'")

    existing = db.exec(
        select(ApprovalPolicy).where(
            ApprovalPolicy.project_id == project.id,
            ApprovalPolicy.tool_name == tool_name,
        )
    ).first()
    if existing:
        existing.action = action
        existing.risk = tool.risk.value
        db.add(existing)
        db.commit()
        db.refresh(existing)
        return {"status": "ok", "policy": existing.model_dump()}

    policy = ApprovalPolicy(
        project_id=project.id,
        tool_name=tool_name,
        risk=tool.risk.value,
        action=action,
    )
    db.add(policy)
    db.commit()
    db.refresh(policy)
    return {"status": "ok", "policy": policy.model_dump()}


@router.delete("/{project_slug}/policies/{tool_name}")
def delete_project_policy(
    project_slug: str,
    tool_name: str,
    db: Session = Depends(get_db_session),
):
    """Remove a per-project ApprovalPolicy override."""
    project = db.exec(select(Project).where(Project.slug == project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    existing = db.exec(
        select(ApprovalPolicy).where(
            ApprovalPolicy.project_id == project.id,
            ApprovalPolicy.tool_name == tool_name,
        )
    ).first()
    if not existing:
        raise HTTPException(status_code=404, detail="Policy not found")
    db.delete(existing)
    db.commit()
    return {"status": "deleted", "tool_name": tool_name}


@router.put("/{project_slug}/settings")
def update_project_settings(
    project_slug: str,
    request: UpdateProjectSettingsRequest,
    db: Session = Depends(get_db_session),
):
    """Update per-project settings such as the Auto-Verify command."""
    import json

    project = db.exec(select(Project).where(Project.slug == project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        current = json.loads(project.settings_json or "{}")
        if not isinstance(current, dict):
            current = {}
    except ValueError:
        current = {}

    if request.verify_command is not None:
        cmd = request.verify_command.strip()
        if not cmd:
            current.pop("verify_command", None)
        else:
            if len(cmd) > 500 or any(c in cmd for c in ("\n", "\r", "\0")):
                raise HTTPException(status_code=400, detail="verify_command must be a single line <= 500 chars.")
            current["verify_command"] = cmd

    if request.verify_max_retries is not None:
        if request.verify_max_retries < 1 or request.verify_max_retries > 3:
            raise HTTPException(status_code=400, detail="verify_max_retries must be between 1 and 3.")
        current["verify_max_retries"] = int(request.verify_max_retries)

    if request.sandbox_base_image is not None:
        img = request.sandbox_base_image.strip()
        if not img:
            current.pop("sandbox_base_image", None)
        else:
            from chege_agent.sandbox.docker import validate_base_image_name
            try:
                current["sandbox_base_image"] = validate_base_image_name(img)
            except ValueError as ve:
                raise HTTPException(status_code=400, detail=str(ve))

    project.settings_json = json.dumps(current)
    db.add(project)
    db.commit()
    db.refresh(project)
    return {"status": "ok", "settings": current, "project": project.model_dump()}
