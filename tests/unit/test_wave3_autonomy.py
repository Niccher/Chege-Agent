import asyncio
import json
from pathlib import Path
from typing import AsyncIterator

from fastapi.testclient import TestClient
import pytest
from sqlmodel import SQLModel, Session, create_engine, select

from chege_agent.agent.run_manager import RunManager
from chege_agent.db.database import get_db_session
from chege_agent.db.models import Event, Project, Run, Session as DBSession
from chege_agent.main import create_app
from chege_agent.providers.base import ChatChunk, InternalMessage, ModelInfo, ModelOptions, Provider
from chege_agent.sandbox.local import LocalSandbox
from chege_agent.tools.base import ToolContext
from chege_agent.tools.subagent_tools import SpawnSubagentInput, SpawnSubagentTool


@pytest.mark.asyncio
async def test_spawn_subagent_read_only_and_blocks_mutations_and_recursion(tmp_path: Path):
    (tmp_path / "notes.txt").write_text("API port is 8000\n", encoding="utf-8")

    class SubagentScriptedProvider(Provider):
        def __init__(self):
            self.turn = 0
            self.seen_tool_names: list[str] = []

        async def list_models(self) -> list[ModelInfo]:
            return []

        async def stream_chat(
            self,
            model: str,
            messages: list[InternalMessage],
            tools: list[dict],
            options: ModelOptions,
        ) -> AsyncIterator[ChatChunk]:
            self.turn += 1
            self.seen_tool_names = [t["function"]["name"] for t in tools]
            if self.turn == 1:
                # Attempt 1 allowed read tool + 1 forbidden write tool + 1 recursive spawn_subagent
                yield ChatChunk(
                    tool_calls=[
                        {"id": "c1", "function": {"name": "read_file", "arguments": '{"path": "notes.txt"}'}},
                        {"id": "c2", "function": {"name": "write_file", "arguments": '{"path": "pwn.txt", "content": "x"}'}},
                        {"id": "c3", "function": {"name": "spawn_subagent", "arguments": '{"task": "recurse"}'}},
                    ],
                    finish_reason="tool_calls",
                )
            else:
                # Verify both forbidden calls returned ERROR tool responses
                tool_msgs = {m.tool_call_id: m.content for m in messages if m.role == "tool"}
                assert "API port is 8000" in tool_msgs["c1"]
                assert "not permitted" in tool_msgs["c2"]
                assert "not permitted" in tool_msgs["c3"]
                yield ChatChunk(
                    delta_content="Found port 8000 in notes.txt; key AIzaSyD-1234567890abcdefghijklmnopqrstu",
                    finish_reason="stop",
                )

    provider = SubagentScriptedProvider()
    ctx = ToolContext(
        project_slug="demo",
        workspace_root=tmp_path,
        session_id="s1",
        run_id="r1",
        sandbox=LocalSandbox(tmp_path),
        db=None,
        provider=provider,
        model_name="test-model",
    )

    res = await SpawnSubagentTool().run(ctx, SpawnSubagentInput(task="Find the API port", max_steps=5))
    assert not res.is_error
    assert "Found port 8000" in res.content
    assert "AIzaSyD-1234567890" not in res.content
    assert "[REDACTED_GOOGLE_KEY]" in res.content
    assert not (tmp_path / "pwn.txt").exists()
    # Advertised schemas must never include write/exec/subagent tools
    assert "write_file" not in provider.seen_tool_names
    assert "run_command" not in provider.seen_tool_names
    assert "spawn_subagent" not in provider.seen_tool_names


@pytest.mark.asyncio
async def test_auto_verify_loop_feeds_failure_back_and_passes_after_fix(tmp_path: Path, monkeypatch):
    eng = create_engine(f"sqlite:///{tmp_path / 'verify.db'}", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(eng)

    import chege_agent.agent.run_manager as rm_mod
    import chege_agent.db.database as db_mod
    monkeypatch.setattr(db_mod, "get_db_engine", lambda: eng)
    monkeypatch.setattr(rm_mod, "get_db_engine", lambda: eng)

    from chege_agent.core.config import get_settings
    settings = get_settings()
    monkeypatch.setattr(settings, "workdir", tmp_path / "workdir")
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")

    def override_db():
        with Session(eng, expire_on_commit=False) as s:
            yield s

    app = create_app()
    app.dependency_overrides[get_db_session] = override_db
    client = TestClient(app)

    r = client.post("/api/v1/projects", json={"name": "VerifyProj"})
    assert r.status_code == 201
    sess_id = r.json()["default_session_id"]

    # Validation check + set verify_command that succeeds only when ok.txt contains "PASS"
    assert client.put("/api/v1/projects/VerifyProj/settings", json={"verify_max_retries": 99}).status_code == 400
    r_set = client.put(
        "/api/v1/projects/VerifyProj/settings",
        json={"verify_command": "grep -q PASS ok.txt", "verify_max_retries": 2},
    )
    assert r_set.status_code == 200
    assert r_set.json()["settings"]["verify_command"] == "grep -q PASS ok.txt"

    class SelfFixingProvider(Provider):
        def __init__(self):
            self.turn = 0

        async def list_models(self) -> list[ModelInfo]:
            return []

        async def stream_chat(self, model, messages, tools, options) -> AsyncIterator[ChatChunk]:
            self.turn += 1
            if self.turn == 1:
                # Write broken file
                yield ChatChunk(
                    tool_calls=[{"id": "w1", "function": {"name": "write_file", "arguments": '{"path": "ok.txt", "content": "FAIL\\n"}'}}],
                    finish_reason="tool_calls",
                )
            elif self.turn == 2:
                # Claim done -> triggers Auto-Verify, which FAILS
                yield ChatChunk(delta_content="Initial write done.", finish_reason="stop")
            elif self.turn == 3:
                # Verify failure feedback was injected
                assert any("AUTO-VERIFY FAILED" in (m.content or "") for m in messages if m.role == "system")
                yield ChatChunk(
                    tool_calls=[{"id": "w2", "function": {"name": "write_file", "arguments": '{"path": "ok.txt", "content": "PASS\\n"}'}}],
                    finish_reason="tool_calls",
                )
            else:
                # Claim done -> Auto-Verify runs again and PASSES!
                yield ChatChunk(delta_content="Fixed and verified.", finish_reason="stop")

    with Session(eng) as db:
        db.add(Run(id="run-verify-1", session_id=sess_id, status="running", model="m", policy_mode="auto_edit"))
        db.commit()

    mgr = RunManager(provider=SelfFixingProvider(), sandbox_factory=lambda root, slug: LocalSandbox(root))
    await mgr.start_run("run-verify-1", sess_id, "Make ok.txt pass", "m")

    for _ in range(60):
        await asyncio.sleep(0.05)
        with Session(eng) as db:
            if db.get(Run, "run-verify-1").status in ("completed", "failed"):
                break

    with Session(eng) as db:
        assert db.get(Run, "run-verify-1").status == "completed"
        verify_events = db.exec(
            select(Event).where(Event.run_id == "run-verify-1", Event.event_type == "run.verified").order_by(Event.seq.asc())
        ).all()
        assert len(verify_events) == 2
        assert json.loads(verify_events[0].payload_json)["passed"] is False
        assert json.loads(verify_events[1].payload_json)["passed"] is True
