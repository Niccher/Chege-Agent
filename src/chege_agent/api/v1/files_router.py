import base64
from datetime import datetime, timezone
import mimetypes
from pathlib import Path
import re
import subprocess
import uuid
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlmodel import Session, select
from chege_agent.core.config import Settings, get_settings
from chege_agent.db.database import get_db_session
from chege_agent.db.models import Project
from chege_agent.security.paths import resolve_in

router = APIRouter(prefix="/files", tags=["files"])

_MAX_INLINE_BYTES = 5 * 1024 * 1024

_LANGUAGE_BY_EXT: dict[str, str] = {
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".php": "php",
    ".html": "html",
    ".htm": "html",
    ".css": "css",
    ".scss": "scss",
    ".less": "less",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".ini": "ini",
    ".cfg": "ini",
    ".xml": "xml",
    ".svg": "xml",
    ".md": "markdown",
    ".markdown": "markdown",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
    ".sql": "sql",
    ".rs": "rust",
    ".go": "go",
    ".java": "java",
    ".kt": "kotlin",
    ".rb": "ruby",
    ".cs": "csharp",
    ".swift": "swift",
    ".dart": "dart",
    ".lua": "lua",
    ".r": "r",
    ".txt": "plaintext",
    ".env": "bash",
    ".gitignore": "plaintext",
    ".dockerignore": "plaintext",
}

_LANGUAGE_BY_NAME: dict[str, str] = {
    "dockerfile": "dockerfile",
    "makefile": "makefile",
    "cmakelists.txt": "cmake",
    "readme": "markdown",
    "license": "plaintext",
}


def _detect_language(path: Path) -> str:
    name_lower = path.name.lower()
    if name_lower in _LANGUAGE_BY_NAME:
        return _LANGUAGE_BY_NAME[name_lower]
    if name_lower.endswith(".dockerfile"):
        return "dockerfile"
    ext = path.suffix.lower()
    return _LANGUAGE_BY_EXT.get(ext, "plaintext")


class CommitRequest(BaseModel):
    project_slug: str
    message: str = Field(default="Agent update")


@router.get("")
def list_workspace_files(
    project_slug: str,
    directory: str = Query(default="."),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db_session),
):
    project = db.exec(select(Project).where(Project.slug == project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    work_dir = settings.project_root(project_slug)
    try:
        target = resolve_in(work_dir, directory)
    except Exception as e:
        raise HTTPException(status_code=403, detail=str(e))

    if not target.exists():
        return {"files": []}

    files: list[str] = []
    for p in target.rglob("*"):
        if ".git" in p.parts:
            continue
        if p.is_file():
            rel = p.relative_to(work_dir)
            files.append(str(rel).replace("\\", "/"))

    return {"files": sorted(files)}


@router.get("/tree")
def workspace_tree(
    project_slug: str,
    max_depth: int = Query(default=8, ge=1, le=32, description="Maximum folder depth to expand"),
    max_nodes: int = Query(default=500, ge=10, le=5000, description="Maximum nodes to return"),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db_session),
):
    """Return a nested directory tree for the Linux `tree`-style file browser.

    Symlinks are reported as nodes but never traversed, and every directory is
    resolved before reading so a symlink cannot escape the project workspace.
    """
    project = db.exec(select(Project).where(Project.slug == project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    work_dir = settings.project_root(project_slug)
    if not work_dir.exists() or not work_dir.is_dir():
        return {"root": ".", "nodes": [], "truncated": False, "node_count": 0}

    state = {"count": 0, "truncated": False}

    def children(directory: Path, depth: int) -> list[dict]:
        if depth > max_depth:
            state["truncated"] = True
            return []
        entries = []
        try:
            raw = list(directory.iterdir())
        except OSError:
            return []
        for entry in raw:
            if entry.name == ".git" or entry.name.startswith(".git/"):
                continue
            if state["count"] >= max_nodes:
                state["truncated"] = True
                break
            rel = entry.relative_to(work_dir).as_posix()
            if entry.is_symlink():
                node = {"name": entry.name, "path": rel, "type": "symlink", "children": []}
            elif entry.is_dir():
                node = {"name": entry.name, "path": rel, "type": "directory", "children": children(entry, depth + 1)}
            elif entry.is_file():
                node = {"name": entry.name, "path": rel, "type": "file"}
            else:
                continue
            state["count"] += 1
            entries.append(node)
        entries.sort(key=lambda node: (node["type"] != "directory", node["name"].lower()))
        return entries

    nodes = children(work_dir, 1)
    return {
        "root": ".",
        "nodes": nodes,
        "truncated": state["truncated"],
        "node_count": state["count"],
    }


@router.get("/content")
def get_file_content(
    project_slug: str,
    filepath: str,
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db_session),
):
    project = db.exec(select(Project).where(Project.slug == project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    work_dir = settings.project_root(project_slug)
    try:
        full_path = resolve_in(work_dir, filepath)
    except Exception as e:
        raise HTTPException(status_code=403, detail=str(e))

    if not full_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    if full_path.is_dir():
        raise HTTPException(status_code=400, detail="Path is a directory")

    stat = full_path.stat()
    size_bytes = int(stat.st_size)
    modified_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
    guessed_mime, _ = mimetypes.guess_type(full_path.name)
    language = _detect_language(full_path)

    if size_bytes > _MAX_INLINE_BYTES:
        return {
            "content": None,
            "filepath": filepath,
            "kind": "too_large",
            "size_bytes": size_bytes,
            "mime_type": guessed_mime or "application/octet-stream",
            "language": language,
            "line_count": None,
            "modified_at": modified_at,
            "truncated": True,
        }

    with open(full_path, "rb") as f:
        header_chunk = f.read(4096)
        if b"\x00" in header_chunk:
            return {
                "content": None,
                "filepath": filepath,
                "kind": "binary",
                "size_bytes": size_bytes,
                "mime_type": guessed_mime or "application/octet-stream",
                "language": "binary",
                "line_count": None,
                "modified_at": modified_at,
                "truncated": False,
            }

    content = full_path.read_text(encoding="utf-8", errors="replace")
    line_count = len(content.splitlines()) if content else 0
    return {
        "content": content,
        "filepath": filepath,
        "kind": "text",
        "size_bytes": size_bytes,
        "mime_type": guessed_mime or "text/plain",
        "language": language,
        "line_count": line_count,
        "modified_at": modified_at,
        "truncated": False,
    }


@router.get("/diff")
def get_workspace_diff(
    project_slug: str,
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db_session),
):
    project = db.exec(select(Project).where(Project.slug == project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    work_dir = settings.project_root(project_slug)
    # Non-destructive diff (TL-09)
    res = subprocess.run(["git", "diff", "HEAD"], cwd=work_dir, capture_output=True, text=True)
    return {"diff": res.stdout}


@router.post("/commit")
def commit_workspace(
    request: CommitRequest,
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db_session),
):
    project = db.exec(select(Project).where(Project.slug == request.project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    work_dir = settings.project_root(request.project_slug)
    subprocess.run(["git", "add", "."], cwd=work_dir, capture_output=True)
    res = subprocess.run(["git", "commit", "-m", request.message], cwd=work_dir, capture_output=True, text=True)
    status_str = "success" if res.returncode == 0 else "error"
    return {"status": status_str, "output": (res.stdout or res.stderr).strip()}


_ALLOWED_IMAGE_MIMES: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
_ALLOWED_IMAGE_EXTS: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_MAX_IMAGE_UPLOAD_BYTES = 10 * 1024 * 1024


class UploadImageRequest(BaseModel):
    project_slug: str
    filename: str = Field(default="pasted-image.png")
    mime_type: str = Field(default="image/png")
    data_base64: str = Field(description="Raw base64 or data:image/...;base64,... payload")


@router.post("/upload")
def upload_project_image(
    request: UploadImageRequest,
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db_session),
):
    """Save an uploaded or clipboard-pasted image under .chege/uploads/ in the project workspace."""
    project = db.exec(select(Project).where(Project.slug == request.project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    mime = (request.mime_type or "").split(";")[0].strip().lower()
    raw_b64 = (request.data_base64 or "").strip()
    if raw_b64.startswith("data:"):
        header, _, b64_part = raw_b64.partition(",")
        if ";base64" not in header.lower():
            raise HTTPException(status_code=400, detail="Only base64-encoded image uploads are supported")
        mime_from_header = header[5:].split(";")[0].strip().lower()
        if mime_from_header:
            mime = mime_from_header
        raw_b64 = b64_part.strip()

    if mime not in _ALLOWED_IMAGE_MIMES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported image type '{mime}'. Allowed: PNG, JPEG, WEBP, GIF.",
        )

    try:
        img_bytes = base64.b64decode(raw_b64, validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid base64 image payload")

    if not img_bytes:
        raise HTTPException(status_code=400, detail="Image payload is empty")
    if len(img_bytes) > _MAX_IMAGE_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Image exceeds the 10 MB upload limit")

    # Verify actual image magic bytes match an allowed raster image format
    valid_magic = (
        img_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        or img_bytes.startswith(b"\xff\xd8\xff")
        or (len(img_bytes) >= 12 and img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP")
        or img_bytes.startswith((b"GIF87a", b"GIF89a"))
    )
    if not valid_magic:
        raise HTTPException(status_code=400, detail="Uploaded bytes are not a valid PNG, JPEG, WEBP, or GIF image")

    base_name = Path(request.filename or "image").stem
    safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "-", base_name).strip(".-")[:48] or "image"
    ext = _ALLOWED_IMAGE_MIMES[mime]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    unique = uuid.uuid4().hex[:6]
    rel_path = f".chege/uploads/{stamp}-{unique}-{safe_stem}{ext}"

    work_dir = settings.project_root(request.project_slug)
    try:
        dest = resolve_in(work_dir, rel_path)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(img_bytes)
    return {
        "attachment": {
            "path": rel_path,
            "name": f"{safe_stem}{ext}",
            "mime_type": mime,
            "size_bytes": len(img_bytes),
        }
    }


@router.get("/media")
def get_project_media(
    project_slug: str = Query(...),
    path: str = Query(...),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db_session),
):
    """Serve an image file from the project workspace for chat thumbnails."""
    project = db.exec(select(Project).where(Project.slug == project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    work_dir = settings.project_root(project_slug)
    try:
        target = resolve_in(work_dir, path)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="Image not found")

    mime = _ALLOWED_IMAGE_EXTS.get(target.suffix.lower())
    if not mime:
        raise HTTPException(status_code=400, detail="Only image files may be served from /media")

    return FileResponse(str(target), media_type=mime)
