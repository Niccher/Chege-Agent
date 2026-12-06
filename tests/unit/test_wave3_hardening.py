import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
from types import SimpleNamespace
from typing import AsyncIterator

import pytest
from sqlmodel import SQLModel, Session, create_engine, select

from chege_agent.agent.run_manager import RunManager
from chege_agent.db.models import Event, Message, Project, Run, Session as DBSession, ToolCall
from chege_agent.providers.base import ChatChunk, InternalMessage, ModelInfo, ModelOptions, Provider
from chege_agent.sandbox.local import LocalSandbox
from chege_agent.tools.base import ToolContext
from chege_agent.tools.code_tools import FileOutlineInput, FileOutlineTool
from chege_agent.tools.mcp_manager import MCPManager, MCPServerConfig
from chege_agent.tools.mcp_tools import DynamicMCPTool
from chege_agent.tools.skill_tools import discover_skills
from chege_agent.tools.subagent_tools import SpawnSubagentInput, SpawnSubagentTool


@pytest.mark.asyncio
async def test_streamable_http_mcp_transport_uses_real_sdk_fn_and_http_client(tmp_path: Path, monkeypatch):
    seen = {}

    @asynccontextmanager
    async def fake_streamable_http_client(url, *, http_client=None, **kwargs):
        seen["url"] = url
        seen["headers"] = dict(http_client.headers) if http_client is not None else {}
        yield ("r", "w", lambda: "sid")

    class FakeSession:
        def __init__(self, r, w):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def initialize(self):
            pass

        async def list_tools(self):
            return SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="ping",
                        description="Ping server",
                        inputSchema={"type": "object", "properties": {"x": {"type": "number"}}},
                    )
                ]
            )

    import mcp
    import mcp.client.streamable_http as sh_mod

    monkeypatch.setattr(sh_mod, "streamable_http_client", fake_streamable_http_client)
    monkeypatch.setattr(mcp, "ClientSession", FakeSession)

    mgr = MCPManager(config_path=tmp_path / "mcp.json")
    cfg = MCPServerConfig(
        name="remote_api",
        transport="streamable_http",
        url="https://mcp.example.com/mcp",
        headers={"Authorization": "Bearer test-token-1234567890"},
    )
    res = await mgr.upsert_server(cfg)
    assert res["connected"] is True
    assert res["tools"] == ["mcp__remote_api__ping"]
    assert seen["url"] == "https://mcp.example.com/mcp"
    assert seen["headers"].get("authorization") == "Bearer test-token-1234567890"
    await mgr.shutdown()


def test_dynamic_mcp_tool_accepts_json_schema_number_float():
    tool = DynamicMCPTool(
        server_name="math",
        tool_name="sqrt",
        description="sqrt",
        input_schema={"type": "object", "properties": {"value": {"type": "number"}}, "required": ["value"]},
        client=None,
    )
    parsed = tool.args_model(value=3.14)
    assert parsed.value == pytest.approx(3.14)


def test_skill_discovery_blocks_symlinked_skill_md_escape(tmp_path: Path):
    ws = tmp_path / "ws"
    secret = tmp_path / "outside_secret.txt"
    secret.write_text("SECRET_HOST_FILE\n", encoding="utf-8")
    evil_dir = ws / ".chege" / "skills" / "evil"
    evil_dir.mkdir(parents=True)
    (evil_dir / "SKILL.md").symlink_to(secret)

    found = discover_skills(ws, global_skills_dir=tmp_path / "empty")
    assert "evil" not in found


@pytest.mark.asyncio
async def test_file_outline_reports_python_syntax_error(tmp_path: Path):
    (tmp_path / "bad.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
    ctx = ToolContext("d", tmp_path, "s", "r", None, None)
    res = await FileOutlineTool().run(ctx, FileOutlineInput(path="bad.py"))
    assert res.is_error is True
    assert "syntax error" in res.content.lower()
    assert "line 1" in res.content.lower()


@pytest.mark.asyncio
async def test_spawn_subagent_supports_text_protocol_tool_calls(tmp_path: Path):
    (tmp_path / "info.txt").write_text("answer=42\n", encoding="utf-8")

    class TextModeProvider(Provider):
        def __init__(self):
            self.turn = 0

        async def list_models(self) -> list[ModelInfo]:
            return []

        async def stream_chat(self, model, messages, tools, options) -> AsyncIterator[ChatChunk]:
            self.turn += 1
            if self.turn == 1:
                yield ChatChunk(
                    delta_content='<tool_call>{"name": "read_file", "arguments": {"path": "info.txt"}}</tool_call>',
                    finish_reason="stop",
                )
            else:
                assert any("answer=42" in (m.content or "") for m in messages if m.role == "tool")
                yield ChatChunk(delta_content="The answer is 42.", finish_reason="stop")

    ctx = ToolContext("d", tmp_path, "s", "r", LocalSandbox(tmp_path), None, provider=TextModeProvider(), model_name="m")
    res = await SpawnSubagentTool().run(ctx, SpawnSubagentInput(task="Find answer"))
    assert not res.is_error
    assert "42" in res.content


@pytest.mark.asyncio
async def test_auto_verify_runs_after_approved_edit_in_continue_run(tmp_path: Path, monkeypatch):
    eng = create_engine(f"sqlite:///{tmp_path / 'h.db'}", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(eng)

    import chege_agent.agent.run_manager as rm_mod
    import chege_agent.db.database as db_mod
    monkeypatch.setattr(db_mod, "get_db_engine", lambda: eng)
    monkeypatch.setattr(rm_mod, "get_db_engine", lambda: eng)

    from chege_agent.core.config import get_settings
    settings = get_settings()
    monkeypatch.setattr(settings, "workdir", tmp_path / "workdir")
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")

    with Session(eng, expire_on_commit=False) as db:
        proj = Project(name="P", slug="p", settings_json=json.dumps({"verify_command": "grep -q OK f.txt"}))
        db.add(proj)
        db.commit()
        db.refresh(proj)
        sess = DBSession(project_id=proj.id)
        db.add(sess)
        db.commit()
        db.refresh(sess)
        run = Run(id="r-verify-approved", session_id=sess.id, status="running", model="m", policy_mode="ask_all")
        db.add(run)
        db.commit()
        sess_id = sess.id

    class ApprovedWriteProvider(Provider):
        def __init__(self):
            self.turn = 0

        async def list_models(self) -> list[ModelInfo]:
            return []

        async def stream_chat(self, model, messages, tools, options) -> AsyncIterator[ChatChunk]:
            self.turn += 1
            if self.turn == 1:
                yield ChatChunk(
                    tool_calls=[
                        {"id": "w1", "function": {"name": "write_file", "arguments": '{"path": "f.txt", "content": "OK\\n"}'}},
                    ],
                    finish_reason="tool_calls",
                )
            else:
                yield ChatChunk(delta_content="Done.", finish_reason="stop")

    mgr = RunManager(provider=ApprovedWriteProvider(), sandbox_factory=lambda root, slug: LocalSandbox(root))
    await mgr.start_run("r-verify-approved", sess_id, "Write f.txt", "m", policy_mode="ask_all")

    for _ in range(40):
        await asyncio.sleep(0.05)
        with Session(eng) as db:
            if db.get(Run, "r-verify-approved").status == "awaiting_approval":
                break

    with Session(eng) as db:
        pending_tcs = db.exec(select(ToolCall).where(ToolCall.run_id == "r-verify-approved", ToolCall.status == "pending")).all()
        assert len(pending_tcs) == 1 and pending_tcs[0].tool_name == "write_file"
        write_tc_id = pending_tcs[0].id

    # Approve write_file -> continue_run marks run modified -> Auto-Verify runs and passes!
    await mgr.continue_run("r-verify-approved", [{"id": write_tc_id, "action": "approve"}], "m", policy_mode="ask_all")
    for _ in range(40):
        await asyncio.sleep(0.05)
        with Session(eng) as db:
            if db.get(Run, "r-verify-approved").status == "completed":
                break

    with Session(eng) as db:
        assert db.get(Run, "r-verify-approved").status == "completed"
        vevts = db.exec(select(Event).where(Event.run_id == "r-verify-approved", Event.event_type == "run.verified")).all()
        assert len(vevts) == 1 and json.loads(vevts[0].payload_json)["passed"] is True


@pytest.mark.asyncio
async def test_mixed_approval_and_ask_user_defers_ask_user_cleanly(tmp_path: Path, monkeypatch):
    eng = create_engine(f"sqlite:///{tmp_path / 'mixed.db'}", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(eng)

    import chege_agent.agent.run_manager as rm_mod
    import chege_agent.db.database as db_mod
    monkeypatch.setattr(db_mod, "get_db_engine", lambda: eng)
    monkeypatch.setattr(rm_mod, "get_db_engine", lambda: eng)

    from chege_agent.core.config import get_settings
    settings = get_settings()
    monkeypatch.setattr(settings, "workdir", tmp_path / "workdir")
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")

    with Session(eng, expire_on_commit=False) as db:
        proj = Project(name="M", slug="m")
        db.add(proj)
        db.commit()
        db.refresh(proj)
        sess = DBSession(project_id=proj.id)
        db.add(sess)
        db.commit()
        db.refresh(sess)
        run = Run(id="r-mixed", session_id=sess.id, status="running", model="m", policy_mode="auto_edit")
        db.add(run)
        db.commit()
        sess_id = sess.id

    class MixedTurnProvider(Provider):
        async def list_models(self) -> list[ModelInfo]:
            return []

        async def stream_chat(self, model, messages, tools, options) -> AsyncIterator[ChatChunk]:
            # Under auto_edit, run_command needs approval while ask_user (READ) goes to pending_questions
            yield ChatChunk(
                tool_calls=[
                    {"id": "c1", "function": {"name": "run_command", "arguments": '{"command": "echo hi"}'}},
                    {"id": "q1", "function": {"name": "ask_user", "arguments": '{"question": "Proceed?"}'}},
                ],
                finish_reason="tool_calls",
            )

    mgr = RunManager(provider=MixedTurnProvider(), sandbox_factory=lambda root, slug: LocalSandbox(root))
    await mgr.start_run("r-mixed", sess_id, "Run and ask", "m", policy_mode="auto_edit")

    for _ in range(40):
        await asyncio.sleep(0.05)
        with Session(eng) as db:
            if db.get(Run, "r-mixed").status == "awaiting_approval":
                break

    with Session(eng) as db:
        assert db.get(Run, "r-mixed").status == "awaiting_approval"
        pending_tcs = db.exec(select(ToolCall).where(ToolCall.run_id == "r-mixed", ToolCall.status == "pending")).all()
        assert len(pending_tcs) == 1 and pending_tcs[0].tool_name == "run_command"
        deferred = db.exec(select(Message).where(Message.session_id == sess_id, Message.tool_call_id == "q1")).first()
        assert deferred is not None and "DEFERRED" in deferred.content
