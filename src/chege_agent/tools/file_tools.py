import difflib
import mimetypes
import os
from pathlib import Path
from pydantic import BaseModel, Field
import pathspec

from chege_agent.security.paths import resolve_in
from chege_agent.security.scrubber import scrub_secrets
from chege_agent.tools.base import BaseTool, RiskLevel, ToolContext, ToolResult

MAX_TEXT_FILE_BYTES = 5 * 1024 * 1024  # 5 MB safety cap


# ---------------------------------------------------------------------------
# TL-01: edit_file (Search & Replace with diff assistance)
# ---------------------------------------------------------------------------

class EditFileInput(BaseModel):
    path: str = Field(description="Relative path of the file to edit.")
    old_str: str = Field(description="The exact text block to find and replace.")
    new_str: str = Field(description="The replacement text block.")
    replace_all: bool = Field(default=False, description="Whether to replace all occurrences if multiple matches exist.")


class EditFileTool(BaseTool):
    name = "edit_file"
    description = "Precisely search and replace a block of text in a file. If old_str is not unique or not found, provides diff feedback."
    risk = RiskLevel.WRITE
    args_model = EditFileInput

    async def run(self, ctx: ToolContext, args: EditFileInput) -> ToolResult:
        try:
            full_path = resolve_in(ctx.workspace_root, args.path)
        except Exception as e:
            return ToolResult(content=f"ERROR: {str(e)}", is_error=True)

        if not full_path.exists() or not full_path.is_file():
            return ToolResult(content=f"ERROR: File '{args.path}' does not exist.", is_error=True)

        if full_path.stat().st_size > MAX_TEXT_FILE_BYTES:
            return ToolResult(
                content=f"ERROR: File '{args.path}' exceeds the 5MB edit size limit.",
                is_error=True,
            )

        content = full_path.read_text(encoding="utf-8", errors="replace")

        if args.old_str not in content:
            # Produce close matches using difflib to help the model fix its target
            content_lines = content.splitlines(keepends=True)
            old_lines = args.old_str.splitlines(keepends=True)
            diff = "".join(difflib.unified_diff(
                old_lines,
                content_lines[:max(len(old_lines) + 10, 20)],
                fromfile="expected_old_str",
                tofile=args.path,
                n=3,
            ))
            hint = f"\nClosest content diff:\n{diff}" if diff else ""
            return ToolResult(
                content=f"ERROR: 'old_str' was not found in '{args.path}'. Check exact formatting and whitespace.{hint}",
                is_error=True,
            )

        occurrences = content.count(args.old_str)
        if occurrences > 1 and not args.replace_all:
            return ToolResult(
                content=f"ERROR: 'old_str' matches {occurrences} times in '{args.path}'. Provide more context lines to ensure uniqueness, or set replace_all=True.",
                is_error=True,
            )

        if args.replace_all:
            new_content = content.replace(args.old_str, args.new_str)
        else:
            new_content = content.replace(args.old_str, args.new_str, 1)

        try:
            full_path.write_text(new_content, encoding="utf-8")
        except OSError as e:
            return ToolResult(content=f"ERROR writing to '{args.path}': {e}", is_error=True)

        return ToolResult(
            content=f"OK: Successfully replaced {occurrences} occurrence(s) in '{args.path}'.",
            files_changed=[args.path],
        )


# ---------------------------------------------------------------------------
# TL-02: read_file (Line offset, limit, and binary protection)
# ---------------------------------------------------------------------------

class ReadFileInput(BaseModel):
    path: str = Field(description="Relative path of the file to read.")
    offset: int = Field(default=1, description="Line number to start reading from (1-based).")
    limit: int = Field(default=400, description="Maximum number of lines to return (default 400).")


class ReadFileTool(BaseTool):
    name = "read_file"
    description = "Read file contents with line offset and count limit. Refuses binary files."
    risk = RiskLevel.READ
    args_model = ReadFileInput

    async def run(self, ctx: ToolContext, args: ReadFileInput) -> ToolResult:
        try:
            full_path = resolve_in(ctx.workspace_root, args.path)
        except Exception as e:
            return ToolResult(content=f"ERROR: {str(e)}", is_error=True)

        if not full_path.exists():
            return ToolResult(content=f"ERROR: File '{args.path}' not found.", is_error=True)

        if not full_path.is_file():
            return ToolResult(content=f"ERROR: '{args.path}' is a directory, not a file.", is_error=True)

        if full_path.stat().st_size > MAX_TEXT_FILE_BYTES:
            return ToolResult(
                content=f"ERROR: File '{args.path}' exceeds the 5MB read size limit.",
                is_error=True,
            )

        # Check for binary file
        with open(full_path, "rb") as bf:
            chunk = bf.read(1024)
            if b"\0" in chunk:
                mime, _ = mimetypes.guess_type(str(full_path))
                return ToolResult(
                    content=f"ERROR: Cannot read '{args.path}' — binary file detected ({mime or 'unknown format'}).",
                    is_error=True,
                )

        lines = full_path.read_text(encoding="utf-8", errors="replace").splitlines()
        total_lines = len(lines)

        offset = max(1, args.offset)
        limit = max(1, min(args.limit, 1000))
        start_idx = offset - 1
        end_idx = min(start_idx + limit, total_lines)

        if start_idx >= total_lines:
            return ToolResult(
                content=f"File: '{args.path}' has {total_lines} lines. Offset {offset} is beyond the end of the file.",
            )

        selected_lines = lines[start_idx:end_idx]
        numbered = [f"{start_idx + i + 1:4d} | {scrub_secrets(line)}" for i, line in enumerate(selected_lines)]
        header = f"File: {args.path} ({total_lines} total lines, showing {offset}-{end_idx}):\n\n"
        body = "\n".join(numbered)

        return ToolResult(content=header + body)


# ---------------------------------------------------------------------------
# write_file
# ---------------------------------------------------------------------------

class WriteFileInput(BaseModel):
    path: str = Field(description="Relative path of the file to write.")
    content: str = Field(description="Full text content to write.")


class WriteFileTool(BaseTool):
    name = "write_file"
    description = "Write or overwrite a file in the workspace root."
    risk = RiskLevel.WRITE
    args_model = WriteFileInput

    async def run(self, ctx: ToolContext, args: WriteFileInput) -> ToolResult:
        try:
            full_path = resolve_in(ctx.workspace_root, args.path)
        except Exception as e:
            return ToolResult(content=f"ERROR: {str(e)}", is_error=True)

        if full_path.exists() and full_path.is_dir():
            return ToolResult(
                content=f"ERROR: Cannot write to '{args.path}' — target path is an existing directory, not a file.",
                is_error=True,
            )

        try:
            full_path.parent.mkdir(parents=True, exist_ok=True)
            full_path.write_text(args.content, encoding="utf-8")
        except OSError as e:
            return ToolResult(content=f"ERROR writing to '{args.path}': {e}", is_error=True)

        return ToolResult(
            content=f"OK: Written {len(args.content)} characters to '{args.path}'.",
            files_changed=[args.path],
        )


# ---------------------------------------------------------------------------
# delete_file
# ---------------------------------------------------------------------------

class DeleteFileInput(BaseModel):
    path: str = Field(description="Relative path of the file to delete.")


class DeleteFileTool(BaseTool):
    name = "delete_file"
    description = "Delete a file inside the workspace."
    risk = RiskLevel.WRITE
    args_model = DeleteFileInput

    async def run(self, ctx: ToolContext, args: DeleteFileInput) -> ToolResult:
        try:
            full_path = resolve_in(ctx.workspace_root, args.path)
        except Exception as e:
            return ToolResult(content=f"ERROR: {str(e)}", is_error=True)

        if not full_path.exists():
            return ToolResult(content=f"ERROR: File '{args.path}' does not exist.", is_error=True)

        if full_path.is_dir():
            return ToolResult(content=f"ERROR: '{args.path}' is a directory. delete_file only removes files.", is_error=True)

        full_path.unlink()
        return ToolResult(
            content=f"OK: Deleted '{args.path}'.",
            files_changed=[args.path],
        )


# ---------------------------------------------------------------------------
# TL-03: list_files (.gitignore aware & max depth)
# ---------------------------------------------------------------------------

class ListFilesInput(BaseModel):
    directory: str = Field(default=".", description="Relative directory to inspect.")
    max_depth: int = Field(default=3, description="Maximum directory traversal depth.")


class ListFilesTool(BaseTool):
    name = "list_files"
    description = "List files in the workspace, respecting .gitignore rules and max depth limits."
    risk = RiskLevel.READ
    args_model = ListFilesInput

    def _load_gitignore(self, root: Path) -> pathspec.PathSpec:
        patterns = [".git/", "node_modules/", "__pycache__/", ".venv/", "target/", "*.pyc"]
        gi_file = root / ".gitignore"
        if gi_file.exists():
            try:
                patterns.extend(gi_file.read_text(encoding="utf-8").splitlines())
            except Exception:
                pass
        return pathspec.PathSpec.from_lines("gitignore", patterns)

    async def run(self, ctx: ToolContext, args: ListFilesInput) -> ToolResult:
        try:
            base_dir = resolve_in(ctx.workspace_root, args.directory)
        except Exception as e:
            return ToolResult(content=f"ERROR: {str(e)}", is_error=True)

        if not base_dir.exists() or not base_dir.is_dir():
            return ToolResult(content=f"ERROR: Directory '{args.directory}' not found.", is_error=True)

        spec = self._load_gitignore(ctx.workspace_root)
        files: list[str] = []
        root_resolved = ctx.workspace_root.resolve()
        base_resolved = base_dir.resolve()
        max_depth = max(1, args.max_depth)

        # Use os.walk with in-place dirnames pruning so ignored trees like
        # node_modules/ or .git/ are never traversed.
        for current_root, dirnames, filenames in os.walk(base_resolved):
            current_path = Path(current_root)
            rel_base_parts = () if current_path == base_resolved else current_path.relative_to(base_resolved).parts
            depth = len(rel_base_parts)

            kept_dirs: list[str] = []
            for d in dirnames:
                d_path = current_path / d
                rel_to_root = d_path.relative_to(root_resolved)
                rel_str = str(rel_to_root).replace("\\", "/") + "/"
                if spec.match_file(rel_str):
                    continue
                if depth + 1 <= max_depth:
                    kept_dirs.append(d)
                    try:
                        if not any(d_path.iterdir()):
                            files.append(f"{rel_to_root}/ (empty directory)")
                    except OSError:
                        pass
            dirnames[:] = kept_dirs

            if depth + 1 > max_depth:
                continue
            for f in filenames:
                f_path = current_path / f
                rel_to_root = f_path.relative_to(root_resolved)
                rel_str = str(rel_to_root).replace("\\", "/")
                if spec.match_file(rel_str):
                    continue
                try:
                    size = f_path.stat().st_size
                except OSError:
                    size = 0
                files.append(f"{rel_to_root} ({size} bytes)")

        if not files:
            return ToolResult(content=f"Directory '{args.directory}' contains no matching files.")

        files.sort()
        display_limit = 200
        truncated = len(files) > display_limit
        result_lines = files[:display_limit]
        if truncated:
            result_lines.append(f"... and {len(files) - display_limit} more files (use offset/glob to inspect subdirectories)")

        return ToolResult(
            content=f"Files in '{args.directory}' ({len(files)} total):\n" + "\n".join(result_lines),
            truncated=truncated,
        )


# ---------------------------------------------------------------------------
# Vision: inspect_image (delegates workspace/uploaded images to a vision model)
# ---------------------------------------------------------------------------

_VISION_MODEL_PATTERNS = (
    "qwen2.5vl",
    "qwen2.5-vl",
    "qwen2-vl",
    "llama3.2-vision",
    "gemma3",
    "llava",
    "minicpm-v",
    "moondream",
    "bakllava",
    "pixtral",
)
_INSPECT_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_INSPECT_IMAGE_MAX_BYTES = 10 * 1024 * 1024


class InspectImageInput(BaseModel):
    path: str = Field(description="Relative path to the image inside the workspace (e.g. '.chege/uploads/screenshot.png').")
    question: str = Field(
        default="Describe this image in detail and transcribe any visible text, code, or error messages verbatim.",
        description="What to extract or check in the image.",
    )


class InspectImageTool(BaseTool):
    name = "inspect_image"
    description = (
        "Inspect an image file (.png, .jpg, .webp, .gif) inside the workspace using a local vision model "
        "to transcribe text/code/errors or describe UI screenshots."
    )
    risk = RiskLevel.READ
    args_model = InspectImageInput

    @staticmethod
    def _pick_vision_model(installed_names: list[str]) -> str | None:
        for pat in _VISION_MODEL_PATTERNS:
            for name in installed_names:
                low = name.lower()
                if "gemma3:1b" in low or "gemma3-1b" in low:
                    continue
                if pat in low:
                    return name
        return None

    async def run(self, ctx: ToolContext, args: InspectImageInput) -> ToolResult:
        import base64
        import ollama
        from chege_agent.core.config import get_settings

        try:
            full_path = resolve_in(ctx.workspace_root, args.path)
        except Exception as e:
            return ToolResult(content=f"ERROR: {e}", is_error=True)

        if not full_path.exists() or not full_path.is_file():
            return ToolResult(content=f"ERROR: Image '{args.path}' does not exist.", is_error=True)

        if full_path.suffix.lower() not in _INSPECT_IMAGE_EXTS:
            return ToolResult(
                content=f"ERROR: '{args.path}' is not a supported image format (.png, .jpg, .jpeg, .webp, .gif).",
                is_error=True,
            )

        size = full_path.stat().st_size
        if size > _INSPECT_IMAGE_MAX_BYTES:
            return ToolResult(
                content=f"ERROR: Image '{args.path}' is too large ({size} bytes; max 10 MB).",
                is_error=True,
            )

        settings = get_settings()
        client = ollama.AsyncClient(host=settings.ollama_url.rstrip("/"), timeout=float(settings.provider_timeout_seconds or 120.0))
        try:
            resp = await client.list()
            raw_models = resp.get("models", []) if isinstance(resp, dict) else getattr(resp, "models", [])
            installed = [
                (m.get("model", "") if isinstance(m, dict) else getattr(m, "model", ""))
                for m in (raw_models or [])
            ]
            installed = [n for n in installed if n]
        except Exception as e:
            return ToolResult(
                content=f"ERROR: Could not reach Ollama at {settings.ollama_url} to inspect image: {e}",
                is_error=True,
            )

        vision_model = self._pick_vision_model(installed)
        if not vision_model:
            return ToolResult(
                content=(
                    "ERROR: No local vision model is installed in Ollama. "
                    "Open /models and pull 'qwen2.5vl:3b' (fast, ~3.2 GB) or 'qwen2.5vl:7b' (~6 GB), then retry."
                ),
                is_error=True,
            )

        b64_img = base64.b64encode(full_path.read_bytes()).decode("ascii")
        try:
            chat_resp = await client.chat(
                model=vision_model,
                messages=[
                    {
                        "role": "user",
                        "content": args.question.strip() or "Describe this image and transcribe any visible text or code.",
                        "images": [b64_img],
                    }
                ],
                stream=False,
                options={"temperature": 0.1},
            )
            msg = chat_resp.get("message", {}) if isinstance(chat_resp, dict) else getattr(chat_resp, "message", {})
            answer = (msg.get("content", "") if isinstance(msg, dict) else getattr(msg, "content", "")) or ""
            answer = answer.strip()
            if not answer:
                return ToolResult(content=f"Vision model '{vision_model}' returned an empty description.", is_error=True)
            return ToolResult(content=f"[Vision analysis via {vision_model} for {args.path}]\n\n{answer}")
        except Exception as e:
            return ToolResult(
                content=f"ERROR: Vision inspection with '{vision_model}' failed: {e}",
                is_error=True,
            )
