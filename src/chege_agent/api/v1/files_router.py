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
    # 1. Tracked changes (staged + unstaged vs HEAD)
    diff_parts: list[str] = []
    res = subprocess.run(["git", "diff", "HEAD"], cwd=work_dir, capture_output=True, text=True)
    if res.returncode == 0 and res.stdout.strip():
        diff_parts.append(res.stdout.rstrip())

    # 2. Untracked new files (git diff HEAD ignores newly created untracked files!)
    untracked_res = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=work_dir,
        capture_output=True,
        text=True,
    )
    if untracked_res.returncode == 0:
        for rel in [ln.strip() for ln in untracked_res.stdout.splitlines() if ln.strip()]:
            if rel.startswith(".chege/uploads/"):
                continue
            try:
                fpath = resolve_in(work_dir, rel)
                if not fpath.is_file():
                    continue
                raw = fpath.read_bytes()
                if b"\x00" in raw[:4096]:
                    diff_parts.append(
                        f"diff --git a/{rel} b/{rel}\nnew file mode 100644\nBinary file {rel} ({len(raw)} bytes)"
                    )
                else:
                    text = raw.decode("utf-8", errors="replace")
                    lines = text.splitlines()
                    preview_lines = lines[:200]
                    body = "\n".join(f"+{ln}" for ln in preview_lines)
                    if len(lines) > 200:
                        body += f"\n+... ({len(lines) - 200} more lines)"
                    diff_parts.append(
                        f"diff --git a/{rel} b/{rel}\nnew file mode 100644\n--- /dev/null\n+++ b/{rel}\n"
                        f"@@ -0,0 +1,{len(lines)} @@\n{body}"
                    )
            except Exception:
                continue

    # 3. Structured pending changes from git status --porcelain
    changed_files: list[dict[str, str]] = []
    status_res = subprocess.run(["git", "status", "--porcelain"], cwd=work_dir, capture_output=True, text=True)
    if status_res.returncode == 0:
        for line in status_res.stdout.splitlines():
            if len(line) < 4:
                continue
            code = line[:2].strip()
            path = line[3:].strip()
            if path.startswith(".chege/uploads/"):
                continue
            if code == "??":
                kind = "untracked"
            elif "D" in code:
                kind = "deleted"
            elif "A" in code:
                kind = "added"
            else:
                kind = "modified"
            changed_files.append({"code": code, "status": kind, "path": path})

    # 4. Recent commit history from git log
    recent_commits: list[dict[str, str]] = []
    log_res = subprocess.run(
        ["git", "log", "-n", "10", "--format=%h%x1f%s%x1f%cI"],
        cwd=work_dir,
        capture_output=True,
        text=True,
    )
    if log_res.returncode == 0:
        for line in log_res.stdout.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 3:
                recent_commits.append({"hash": parts[0], "message": parts[1], "date": parts[2]})

    return {
        "diff": "\n\n".join(diff_parts),
        "changed_files": changed_files,
        "recent_commits": recent_commits,
    }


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


from chege_agent.core.documents import (
    ALLOWED_DOC_EXTS,
    ALLOWED_IMAGE_EXTS,
    ALLOWED_IMAGE_MIMES,
    MAX_UPLOAD_BYTES,
    extract_document_text,
    validate_upload,
)

_ALLOWED_IMAGE_MIMES = ALLOWED_IMAGE_MIMES
_ALLOWED_IMAGE_EXTS = ALLOWED_IMAGE_EXTS
_MAX_IMAGE_UPLOAD_BYTES = MAX_UPLOAD_BYTES


class UploadImageRequest(BaseModel):
    project_slug: str
    filename: str = Field(default="pasted-image.png")
    mime_type: str = Field(default="")
    data_base64: str = Field(description="Raw base64 or data:<mime>;base64,... payload")


@router.post("/upload")
def upload_project_image(
    request: UploadImageRequest,
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db_session),
):
    """Save an uploaded image or document under .chege/uploads/ in the project workspace."""
    project = db.exec(select(Project).where(Project.slug == request.project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    mime = (request.mime_type or "").split(";")[0].strip().lower()
    raw_b64 = (request.data_base64 or "").strip()
    if raw_b64.startswith("data:"):
        header, _, b64_part = raw_b64.partition(",")
        if ";base64" not in header.lower():
            raise HTTPException(status_code=400, detail="Only base64-encoded file uploads are supported")
        mime_from_header = header[5:].split(";")[0].strip().lower()
        if mime_from_header and mime_from_header != "application/octet-stream":
            mime = mime_from_header
        raw_b64 = b64_part.strip()

    try:
        file_bytes = base64.b64decode(raw_b64, validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid base64 file payload")

    if len(file_bytes) > _MAX_IMAGE_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File exceeds the 10 MB upload limit")

    try:
        kind, ext, canonical_mime = validate_upload(request.filename, mime, file_bytes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    base_name = Path(request.filename or ("image" if kind == "image" else "document")).stem
    safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "-", base_name).strip(".-")[:48] or (
        "image" if kind == "image" else "document"
    )
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    unique = uuid.uuid4().hex[:6]
    rel_path = f".chege/uploads/{stamp}-{unique}-{safe_stem}{ext}"

    work_dir = settings.project_root(request.project_slug)
    try:
        dest = resolve_in(work_dir, rel_path)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(file_bytes)
    return {
        "attachment": {
            "path": rel_path,
            "name": f"{safe_stem}{ext}",
            "mime_type": canonical_mime,
            "size_bytes": len(file_bytes),
            "kind": kind,
        }
    }


@router.get("/preview")
def preview_project_attachment(
    project_slug: str = Query(...),
    path: str = Query(...),
    settings: Settings = Depends(get_settings),
    db: Session = Depends(get_db_session),
):
    """Return preview metadata and extracted text for an uploaded document or image."""
    project = db.exec(select(Project).where(Project.slug == project_slug)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    work_dir = settings.project_root(project_slug)
    try:
        target = resolve_in(work_dir, path)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    ext = target.suffix.lower()
    size_bytes = target.stat().st_size
    if ext in ALLOWED_IMAGE_EXTS:
        return {
            "path": path,
            "name": target.name,
            "kind": "image",
            "mime_type": ALLOWED_IMAGE_EXTS[ext],
            "size_bytes": size_bytes,
            "content": "",
            "truncated": False,
        }

    if ext not in ALLOWED_DOC_EXTS:
        raise HTTPException(status_code=400, detail=f"Preview is not supported for '{ext or 'unknown'}' files")

    text, truncated = extract_document_text(target, max_chars=24000)
    return {
        "path": path,
        "name": target.name,
        "kind": "document",
        "mime_type": ALLOWED_DOC_EXTS[ext],
        "size_bytes": size_bytes,
        "content": text,
        "truncated": truncated,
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
