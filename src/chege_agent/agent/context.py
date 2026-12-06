import base64
import json
from pathlib import Path
from chege_agent.agent.compaction import slice_unsummarized
from chege_agent.core.documents import ALLOWED_IMAGE_EXTS, ALLOWED_IMAGE_MIMES, extract_document_text
from chege_agent.db.models import Message, Project, Session as DBSession
from chege_agent.providers.base import InternalMessage, sanitize_tool_call_sequence
from chege_agent.security.paths import resolve_in
from chege_agent.tools.skill_tools import discover_skills


def estimate_tokens(text: str) -> int:
    """Fast approximation of token count (chars / 3.5)."""
    if not text:
        return 0
    return max(1, int(len(text) / 3.5))


class ContextBuilder:
    """
    Assembles, sizes, and compacts conversation context within a model's token budget (CTX-01).
    Loads AGENTS.md / CHEGE.md rules automatically (CTX-02).
    """

    def __init__(self, workspace_root: Path, project: Project, session: DBSession, max_budget: int = 16384):
        self.workspace_root = workspace_root
        self.project = project
        self.session = session
        self.max_budget = max_budget

    def load_project_rules(self) -> str:
        """Load AGENTS.md or CHEGE.md from workspace root if present (CTX-02)."""
        for filename in ["AGENTS.md", "CHEGE.md", ".chege/rules.md"]:
            candidate = self.workspace_root / filename
            if candidate.exists() and candidate.is_file():
                try:
                    return candidate.read_text(encoding="utf-8").strip()
                except Exception:
                    pass
        return ""

    def build_system_prompt(
        self,
        extra_instructions: str | None = None,
        use_native_tools: bool = True,
    ) -> str:
        """Construct system instruction block without hardcoded host paths (CTX-03)."""
        rules = self.load_project_rules()
        lines = [
            "You are Chege, an autonomous software engineering agent running inside an isolated project workspace.",
            "You can design, build, refactor, test, and debug code, as well as orchestrate general tools.",
            "",
            "## Project Context",
            f"- **Project Name**: {self.project.name} ({self.project.slug})",
            "- **Working Directory**: All relative tool file paths resolve inside the workspace root.",
        ]

        if self.project.brain_goal:
            lines.append(f"- **Project Goal**: {self.project.brain_goal}")
        if self.project.brain_stack:
            lines.append(f"- **Tech Stack**: {self.project.brain_stack}")
        if self.project.brain_notes:
            lines.append(f"- **Architecture & Constraints**: {self.project.brain_notes}")

        # Active Todo List (AGT-09)
        try:
            todos = json.loads(self.session.todo_list_json)
            if todos:
                lines.append("- **Active Tasks / Plan**:")
                for item in todos:
                    status_mark = "✓" if item.get("status") == "completed" else "○"
                    lines.append(f"  {status_mark} [{item.get('id', '')}] {item.get('title', '')}")
        except Exception:
            pass

        if rules:
            lines.extend([
                "",
                "## Project-Specific Rules (from AGENTS.md / CHEGE.md)",
                rules,
            ])

        skills = discover_skills(self.workspace_root)
        if skills:
            lines.extend([
                "",
                "## Available Skills (call `read_skill` on demand before following one)",
            ])
            for skill in skills.values():
                lines.append(f"- **{skill.name}**: {skill.description}")

        lines.extend([
            "",
            "## Operational Guidelines",
            "- Proactively inspect existing files using list_files, read_file, or grep before modifying anything.",
            "- When editing files, prefer edit_file with precise context matching instead of overwriting whole files.",
            "- After modifying code, run tests or validation commands using run_command to verify changes.",
            "- If a required compiler, runtime, or CLI tool is missing in the sandbox (check with `which <bin>` or `command -v <bin>`), call `install_package` (e.g. apt: ['gcc', 'g++']) to install it into the project sandbox instead of giving up.",
            "- If the user asks you to create, edit, read, delete, compile, run or test files, call the corresponding tool. Do not describe a file write or shell command in prose and stop.",
            "- Never present a tool invocation as a shell snippet, `write_file path ...` line, or code block. A response that only describes tool commands without calling a tool is incomplete.",
            "- When the user attaches an image or references an image file in the workspace (e.g. `.chege/uploads/...`) and you cannot view images natively, call `inspect_image` with that path to read its contents.",
            "- Keep internal reasoning brief and decisive: once you know the next tool call or answer, emit it immediately without second-guessing or restating what you already observed.",
        ])
        if not use_native_tools:
            lines.append(
                '- In text protocol mode, invoke tools strictly using: <tool_call>{"name": "tool_name", "arguments": {...}}</tool_call>'
            )
        lines.append("- Explanations should be direct and concise.")

        if extra_instructions:
            lines.extend(["", "## Extra User Instructions", extra_instructions])

        return "\n".join(lines)

    def assemble_messages(
        self,
        history: list[Message],
        system_prompt: str,
        reserve_for_completion: int = 1024,
        tool_tokens: int = 0,
    ) -> list[InternalMessage]:
        """Assemble messages inside the budget, accounting for tools (CTX-01).

        ``tool_tokens`` is the serialized size of the provider tool schemas.
        They are attached to the request *after* history assembly, so they must
        be subtracted here or the final request can exceed the server's n_ctx.
        """
        budget_limit = self.max_budget - reserve_for_completion - tool_tokens
        system_tokens = estimate_tokens(system_prompt)
        summary_msg: InternalMessage | None = None
        summary_tokens = 0
        if getattr(self.session, "summary_text", ""):
            summary_content = "## Earlier Session Summary (Compacted)\n" + self.session.summary_text.strip()
            summary_msg = InternalMessage(role="system", content=summary_content)
            summary_tokens = estimate_tokens(summary_content)

        remaining_budget = max(512, budget_limit - system_tokens - summary_tokens)
        active_history = slice_unsummarized(history, getattr(self.session, "summary_up_to_message_id", None))

        # Reverse iterate through unsummarized history to include the most recent messages first
        selected: list[InternalMessage] = []
        accumulated_tokens = 0

        for idx, msg in enumerate(reversed(active_history)):
            content = msg.content or ""
            # If this is an older tool result (> 4 messages in the past), stub it to save context
            if idx > 4 and msg.role == "tool" and len(content) > 300:
                line_count = len(content.splitlines())
                content = f"[{msg.tool_name or 'tool'} output — {line_count} lines, elided for brevity]"

            tool_calls = None
            if msg.tool_calls_json:
                try:
                    tool_calls = json.loads(msg.tool_calls_json)
                except Exception:
                    pass

            # Skip persisted failure-only assistant markers (empty content and no tool_calls)
            # so strict provider APIs (Anthropic, Gemini, OpenAI) never reject resumed history.
            if msg.role == "assistant" and not content.strip() and not tool_calls:
                continue

            images: list[dict] | None = None
            raw_media = getattr(msg, "media_json", None)
            if raw_media and msg.role == "user":
                try:
                    items = json.loads(raw_media)
                except Exception:
                    items = []
                if isinstance(items, list) and items:
                    loaded_images: list[dict] = []
                    attached_image_paths: list[str] = []
                    doc_items: list[str] = []
                    for item in items:
                        if not isinstance(item, dict) or not item.get("path"):
                            continue
                        rel_path = str(item["path"])
                        item_mime = str(item.get("mime_type") or "").split(";")[0].strip().lower()
                        item_kind = str(item.get("kind") or "").lower()
                        ext = Path(rel_path).suffix.lower()
                        is_image = (
                            item_kind == "image"
                            or item_mime in ALLOWED_IMAGE_MIMES
                            or (item_mime in ("", "application/octet-stream") and not item_kind and ext in ALLOWED_IMAGE_EXTS)
                        )
                        if is_image:
                            attached_image_paths.append(rel_path)
                            # Only base64-load recent user images (last 4 turns) to keep payloads lean
                            if idx <= 6:
                                try:
                                    img_file = resolve_in(self.workspace_root, rel_path)
                                    if img_file.exists() and img_file.is_file() and img_file.stat().st_size <= 10 * 1024 * 1024:
                                        loaded_images.append({
                                            "path": rel_path,
                                            "mime_type": item_mime if item_mime in ALLOWED_IMAGE_MIMES else ALLOWED_IMAGE_EXTS.get(ext, "image/png"),
                                            "data": base64.b64encode(img_file.read_bytes()).decode("ascii"),
                                        })
                                except Exception:
                                    pass
                        else:
                            doc_items.append(rel_path)

                    attached_doc_blocks: list[str] = []
                    if doc_items:
                        # Cap total inline document text to a safe fraction of remaining_budget
                        # so multiple attached documents never starve or drop the current turn.
                        max_doc_chars_total = min(8000, max(1200, int(remaining_budget * 1.4)))
                        per_doc_chars = max(400, max_doc_chars_total // len(doc_items))
                        for rel_path in doc_items:
                            excerpt = ""
                            if idx <= 6:
                                try:
                                    doc_file = resolve_in(self.workspace_root, rel_path)
                                    if doc_file.exists() and doc_file.is_file():
                                        doc_text, truncated = extract_document_text(doc_file, max_chars=per_doc_chars)
                                        if doc_text.strip():
                                            trunc_note = "\n[... truncated; use read_file to inspect full document ...]" if truncated else ""
                                            excerpt = f"\n```\n{doc_text.strip()}{trunc_note}\n```"
                                except Exception:
                                    pass
                            attached_doc_blocks.append(
                                f"[Attached document saved in workspace: {rel_path}]{excerpt}"
                            )
                    if attached_image_paths:
                        paths_note = "\n\n[Attached image(s) saved in workspace: " + ", ".join(attached_image_paths) + "]"
                        if paths_note not in content:
                            content = (content + paths_note).strip()
                    if attached_doc_blocks:
                        docs_note = "\n\n" + "\n\n".join(attached_doc_blocks)
                        if docs_note not in content:
                            content = (content + docs_note).strip()
                    if loaded_images:
                        images = loaded_images

            item_tokens = estimate_tokens(content)
            if accumulated_tokens + item_tokens > remaining_budget:
                if not selected:
                    # Never drop the most recent message completely: fit it inside the budget.
                    max_chars = max(256, int(remaining_budget * 3.0))
                    if len(content) > max_chars:
                        content = content[:max_chars] + "\n[... truncated to fit context window ...]"
                    item_tokens = estimate_tokens(content)
                else:
                    # Truncate older context if budget is exceeded
                    break

            accumulated_tokens += item_tokens
            selected.append(
                InternalMessage(
                    role=msg.role,
                    content=content,
                    thinking=msg.thinking,
                    tool_calls=tool_calls,
                    tool_call_id=msg.tool_call_id,
                    tool_name=msg.tool_name,
                    images=images,
                )
            )

        selected.reverse()
        # Enforce strict assistant(tool_calls) -> tool adjacency so strict
        # frontier APIs (DeepSeek, OpenAI, Anthropic, Gemini) never reject
        # truncated, interrupted, or cross-provider conversation history.
        selected = sanitize_tool_call_sequence(selected)
        # Ensure system prompt (and optional compacted summary) come first
        prefix = [InternalMessage(role="system", content=system_prompt)]
        if summary_msg is not None:
            prefix.append(summary_msg)
        return prefix + selected
