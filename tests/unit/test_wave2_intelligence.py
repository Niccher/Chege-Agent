from pathlib import Path
from typing import AsyncIterator

import pytest

from chege_agent.agent.compaction import (
    compact_session_history,
    find_compaction_split,
    slice_unsummarized,
)
from chege_agent.agent.context import ContextBuilder
from chege_agent.db.models import Message, Project, Session as DBSession
from chege_agent.providers.base import ChatChunk, InternalMessage, ModelInfo, ModelOptions, Provider
from chege_agent.tools.base import ToolContext
from chege_agent.tools.code_tools import (
    FileOutlineInput,
    FileOutlineTool,
    FindSymbolInput,
    FindSymbolTool,
)
from chege_agent.tools.skill_tools import ReadSkillInput, ReadSkillTool, discover_skills


def _ctx(workspace: Path) -> ToolContext:
    return ToolContext(
        project_slug="demo",
        workspace_root=workspace,
        session_id="s1",
        run_id="r1",
        sandbox=None,
        db=None,
    )


@pytest.mark.asyncio
async def test_file_outline_and_find_symbol_python_and_ts(tmp_path: Path):
    (tmp_path / ".gitignore").write_text("ignored_dir/\n", encoding="utf-8")
    (tmp_path / "ignored_dir").mkdir()
    (tmp_path / "ignored_dir" / "secret.py").write_text("def SecretHelper():\n    pass\n", encoding="utf-8")

    (tmp_path / "app.py").write_text(
        "class UserService:\n"
        "    async def fetch_user(self, user_id):\n"
        "        return user_id\n\n"
        "def helper_fn(x):\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    (tmp_path / "client.ts").write_text(
        "export interface AuthToken {\n  value: string;\n}\n"
        "export async function loginUser(name: string) {\n  return name;\n}\n",
        encoding="utf-8",
    )

    ctx = _ctx(tmp_path)
    py_out = await FileOutlineTool().run(ctx, FileOutlineInput(path="app.py"))
    assert not py_out.is_error
    assert "class UserService" in py_out.content
    assert "async def fetch_user(self, user_id)" in py_out.content
    assert "def helper_fn(x)" in py_out.content

    ts_out = await FileOutlineTool().run(ctx, FileOutlineInput(path="client.ts"))
    assert not ts_out.is_error
    assert "AuthToken" in ts_out.content
    assert "loginUser" in ts_out.content

    # Path traversal must be rejected
    esc = await FileOutlineTool().run(ctx, FileOutlineInput(path="../outside.py"))
    assert esc.is_error

    # find_symbol finds definitions across languages and respects .gitignore
    found = await FindSymbolTool().run(ctx, FindSymbolInput(name="User"))
    assert "app.py:" in found.content and "client.ts:" in found.content
    ignored = await FindSymbolTool().run(ctx, FindSymbolInput(name="SecretHelper"))
    assert "No symbol definitions found" in ignored.content


@pytest.mark.asyncio
async def test_project_skills_discovery_prompt_index_and_read_skill(tmp_path: Path):
    skills_dir = tmp_path / ".chege" / "skills" / "api-design"
    skills_dir.mkdir(parents=True)
    (skills_dir / "SKILL.md").write_text(
        "---\n"
        "name: api-design\n"
        "description: Design versioned FastAPI routers cleanly.\n"
        "---\n"
        "# API Design Guide\n"
        "Never leak AIzaSyD-1234567890abcdefghijklmnopqrstu in examples.\n",
        encoding="utf-8",
    )

    discovered = discover_skills(tmp_path, global_skills_dir=tmp_path / "no-global")
    assert "api-design" in discovered
    assert "versioned FastAPI routers" in discovered["api-design"].description

    proj = Project(name="Demo", slug="demo")
    sess = DBSession(project_id=proj.id)
    prompt = ContextBuilder(tmp_path, proj, sess).build_system_prompt()
    assert "## Available Skills" in prompt
    assert "**api-design**" in prompt

    res = await ReadSkillTool().run(_ctx(tmp_path), ReadSkillInput(name="api-design"))
    assert not res.is_error
    assert "API Design Guide" in res.content
    assert "AIzaSyD-1234567890" not in res.content
    assert "[REDACTED_GOOGLE_KEY]" in res.content


@pytest.mark.asyncio
async def test_auto_compaction_split_fallback_and_context_injection(tmp_path: Path):
    # Build 10 messages where index 5 is a `tool` response paired with index 4 `assistant`
    msgs = [
        Message(id="m1", session_id="s1", role="user", content="Goal: build auth"),
        Message(id="m2", session_id="s1", role="assistant", content="Planning..."),
        Message(id="m3", session_id="s1", role="user", content="Also add tests"),
        Message(id="m4", session_id="s1", role="assistant", content="Reading files"),
        Message(id="m5", session_id="s1", role="assistant", content="", tool_calls_json='[{"id":"c1","function":{"name":"read_file","arguments":"{}"}}]'),
        Message(id="m6", session_id="s1", role="tool", tool_call_id="c1", tool_name="read_file", content="file contents"),
        Message(id="m7", session_id="s1", role="assistant", content="Done reading"),
        Message(id="m8", session_id="s1", role="user", content="Now edit"),
        Message(id="m9", session_id="s1", role="assistant", content="Editing"),
        Message(id="m10", session_id="s1", role="user", content="Verify"),
    ]

    split = find_compaction_split(msgs)
    assert split > 0
    # Remaining suffix must NEVER start with an orphaned `tool` message
    assert msgs[split].role != "tool"

    class FailingProvider(Provider):
        async def list_models(self) -> list[ModelInfo]:
            return []

        async def stream_chat(self, model, messages, tools, options) -> AsyncIterator[ChatChunk]:
            raise RuntimeError("provider unavailable")
            yield  # pragma: no cover

    summary = await compact_session_history(FailingProvider(), "m", msgs[:split])
    assert "Goal: build auth" in summary
    assert "read_file" in summary

    # ContextBuilder injects summary and slices history after summary_up_to_message_id
    proj = Project(name="Demo", slug="demo")
    sess = DBSession(project_id=proj.id, summary_text=summary, summary_up_to_message_id=msgs[split - 1].id)
    builder = ContextBuilder(tmp_path, proj, sess, max_budget=4096)
    assembled = builder.assemble_messages(msgs, "sys prompt")

    assert assembled[0].role == "system"
    assert assembled[1].role == "system"
    assert "Earlier Session Summary" in assembled[1].content
    assert slice_unsummarized(msgs, sess.summary_up_to_message_id)[0].id == msgs[split].id
    assert assembled[2].role != "tool"
