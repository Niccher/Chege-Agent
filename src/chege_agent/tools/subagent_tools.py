"""Read-only research subagent tool for isolated codebase exploration.

Allows the main agent to delegate broad investigation tasks to a short-lived,
in-memory agent loop with its own clean context window and a strict READ-only
tool subset (no file mutations, no shell execution, no nested subagents).
"""
from __future__ import annotations

import asyncio
import json
import re
import time

from pydantic import BaseModel, Field

from chege_agent.core.logging import get_logger
from chege_agent.providers.base import InternalMessage, ModelOptions
from chege_agent.security.scrubber import scrub_secrets
from chege_agent.tools.base import BaseTool, RiskLevel, ToolContext, ToolResult

logger = get_logger("tools.subagent")

READ_ONLY_SUBAGENT_TOOLS = (
    "list_files",
    "read_file",
    "grep",
    "file_outline",
    "find_symbol",
    "read_skill",
    "git_status",
    "git_diff",
    "git_log",
)

MAX_SUBAGENT_REPORT_CHARS = 8192
_TEXT_TOOL_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL)


def _parse_text_tool_calls(content: str) -> list[dict]:
    """Parse `<tool_call>{...}</tool_call>` blocks for text-protocol local models."""
    calls: list[dict] = []
    for match in _TEXT_TOOL_RE.finditer(content or ""):
        raw = match.group(1).strip()
        try:
            data, _ = json.JSONDecoder().raw_decode(raw)
            if isinstance(data, dict) and "name" in data and "arguments" in data:
                calls.append({
                    "id": f"sub_tc_{len(calls) + 1}",
                    "function": {"name": data["name"], "arguments": data["arguments"]},
                })
        except Exception:
            continue
    return calls


class SpawnSubagentInput(BaseModel):
    task: str = Field(
        description="Clear, focused read-only research question or codebase investigation task."
    )
    max_steps: int = Field(
        default=6,
        description="Maximum reasoning/tool steps for the subagent (clamped to 1-12).",
    )


class SpawnSubagentTool(BaseTool):
    name = "spawn_subagent"
    description = (
        "Delegate a read-only codebase research task to an isolated subagent with its own "
        "clean context window and return a concise summary."
    )
    risk = RiskLevel.READ
    args_model = SpawnSubagentInput

    async def run(self, ctx: ToolContext, args: SpawnSubagentInput) -> ToolResult:
        task = (args.task or "").strip()
        if not task:
            return ToolResult(content="ERROR: Subagent task cannot be empty.", is_error=True)

        if ctx.provider is None:
            return ToolResult(
                content="ERROR: Subagent execution is unavailable (no active provider in context).",
                is_error=True,
            )

        from chege_agent.tools import governance
        from chege_agent.tools.registry import get_tool_registry

        registry = get_tool_registry()
        allowed_names: list[str] = []
        for name in READ_ONLY_SUBAGENT_TOOLS:
            if registry.get(name) is None:
                continue
            if ctx.db is not None and not governance.is_enabled(ctx.db, name):
                continue
            allowed_names.append(name)

        allowed_set = set(allowed_names)
        tool_schemas = registry.get_schemas(allowed_names)
        max_steps = max(1, min(int(args.max_steps or 6), 12))

        sub_ctx = ToolContext(
            project_slug=ctx.project_slug,
            workspace_root=ctx.workspace_root,
            session_id=ctx.session_id,
            run_id=ctx.run_id,
            sandbox=ctx.sandbox,
            db=ctx.db,
            provider=None,  # Explicitly prevent nested subagent recursion
            model_name=ctx.model_name,
            cancel_evt=ctx.cancel_evt,
            deadline=ctx.deadline,
        )

        messages: list[InternalMessage] = [
            InternalMessage(
                role="system",
                content=(
                    "You are a focused, READ-ONLY codebase research subagent. "
                    "Use the provided read-only inspection tools to answer the research task accurately. "
                    "Return a concise, factual summary citing exact file paths and line numbers."
                ),
            ),
            InternalMessage(role="user", content=task),
        ]

        sub_deadline = time.monotonic() + 120.0
        if ctx.deadline is not None:
            sub_deadline = min(sub_deadline, ctx.deadline)

        final_report = ""
        for _step in range(max_steps):
            if ctx.cancel_evt is not None and ctx.cancel_evt.is_set():
                return ToolResult(content="ERROR: Subagent cancelled.", is_error=True)

            remaining = sub_deadline - time.monotonic()
            if remaining <= 0:
                return ToolResult(content="ERROR: Subagent timed out before completing research.", is_error=True)

            acc_text: list[str] = []
            tool_calls: list[dict] = []
            try:
                async with asyncio.timeout(remaining):
                    async for chunk in ctx.provider.stream_chat(
                        model=ctx.model_name or "default",
                        messages=messages,
                        tools=tool_schemas,
                        options=ModelOptions(temperature=0.1, top_p=0.9),
                    ):
                        if chunk.delta_content:
                            acc_text.append(chunk.delta_content)
                        if chunk.tool_calls:
                            tool_calls.extend(chunk.tool_calls)
            except TimeoutError:
                return ToolResult(content="ERROR: Subagent timed out waiting for model.", is_error=True)
            except Exception as exc:
                return ToolResult(content=f"ERROR: Subagent model error: {scrub_secrets(str(exc))}", is_error=True)

            content = "".join(acc_text).strip()
            effective_calls = tool_calls or _parse_text_tool_calls(content)
            if not effective_calls:
                final_report = content or "(Subagent completed without output.)"
                break

            messages.append(InternalMessage(role="assistant", content=content, tool_calls=effective_calls))

            for tc in effective_calls:
                fn = tc.get("function") or {}
                fn_name = str(fn.get("name") or "")
                fn_args = fn.get("arguments") or {}
                tc_id = str(tc.get("id") or fn_name)

                if isinstance(fn_args, str):
                    try:
                        fn_args = json.loads(fn_args)
                    except ValueError:
                        fn_args = {}

                if fn_name not in allowed_set:
                    messages.append(
                        InternalMessage(
                            role="tool",
                            tool_name=fn_name,
                            tool_call_id=tc_id,
                            content=f"ERROR: Tool '{fn_name}' is not permitted in read-only research subagent.",
                        )
                    )
                    continue

                tool_inst = registry.get(fn_name)
                try:
                    parsed = tool_inst.args_model(**fn_args)
                    res = await tool_inst.run(sub_ctx, parsed)
                    out_text = scrub_secrets(res.content)[:4000]
                except Exception as exc:
                    out_text = f"ERROR executing {fn_name}: {scrub_secrets(str(exc))}"

                messages.append(
                    InternalMessage(
                        role="tool",
                        tool_name=fn_name,
                        tool_call_id=tc_id,
                        content=out_text,
                    )
                )

        if not final_report:
            final_report = "Subagent reached its step limit without producing a final summary."

        clean = scrub_secrets(final_report)
        truncated = len(clean) > MAX_SUBAGENT_REPORT_CHARS
        if truncated:
            clean = clean[:MAX_SUBAGENT_REPORT_CHARS] + "\n\n... [Subagent report truncated at 8KB]"
        return ToolResult(content=clean, truncated=truncated)
