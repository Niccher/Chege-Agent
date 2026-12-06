import asyncio
from pathlib import Path
from typing import AsyncIterator

from fastapi.testclient import TestClient
import pathspec
import pytest
from sqlmodel import SQLModel, Session, create_engine, select

from chege_agent.agent.approval_engine import ApprovalEngine
from chege_agent.agent.run_manager import RunManager
from chege_agent.core.config import Settings
from chege_agent.db.database import get_db_session
from chege_agent.db.models import ApprovalPolicy, Message, Project, Run, Session as DBSession, ToolCall
from chege_agent.main import create_app
from chege_agent.providers.base import ChatChunk, InternalMessage, ModelInfo, ModelOptions, Provider
from chege_agent.sandbox.local import LocalSandbox
from chege_agent.tools import governance
from chege_agent.tools.registry import get_tool_registry


class AskUserScriptedProvider(Provider):
    """Turn 1 calls ask_user; Turn 2 confirms it received the user's reply."""

    def __init__(self):
        self.turn = 0
        self.seen_messages: list[list[InternalMessage]] = []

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
        self.seen_messages.append(messages)
        if self.turn == 1:
            yield ChatChunk(
                tool_calls=[{
                    "id": "call_ask_1",
                    "type": "function",
                    "function": {
                        "name": "ask_user",
                        "arguments": '{"question": "Which port should we use?", "options": ["8000", "9000"]}',
                    },
                }],
                finish_reason="tool_calls",
            )
        else:
            yield ChatChunk(delta_content="Using port 9000 as requested.", finish_reason="stop")


@pytest.mark.asyncio
async def test_ask_user_pauses_and_resumes_on_reply(tmp_path: Path, monkeypatch):
    eng = create_engine(f"sqlite:///{tmp_path / 'ask.db'}", connect_args={"check_same_thread": False})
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
        proj = Project(name="Demo", slug="demo")
        db.add(proj)
        db.commit()
        db.refresh(proj)
        sess = DBSession(project_id=proj.id, title="T1")
        db.add(sess)
        db.commit()
        db.refresh(sess)
        run = Run(id="run-ask-1", session_id=sess.id, status="running", model="test-model", policy_mode="auto_edit")
        db.add(run)
        db.commit()
        sess_id = sess.id

    provider = AskUserScriptedProvider()
    mgr = RunManager(provider=provider, sandbox_factory=lambda root, slug: LocalSandbox(root))

    await mgr.start_run("run-ask-1", sess_id, "Configure server", "test-model")
    for _ in range(40):
        await asyncio.sleep(0.05)
        with Session(eng) as db:
            if db.get(Run, "run-ask-1").status == "awaiting_input":
                break

    with Session(eng) as db:
        assert db.get(Run, "run-ask-1").status == "awaiting_input"
        tc = db.exec(select(ToolCall).where(ToolCall.run_id == "run-ask-1", ToolCall.tool_name == "ask_user")).first()
        assert tc is not None and tc.status == "pending" and tc.llm_call_id == "call_ask_1"

    # Reject empty reply and oversized reply
    with pytest.raises(ValueError):
        await mgr.reply_to_run("run-ask-1", "   ")
    with pytest.raises(ValueError):
        await mgr.reply_to_run("run-ask-1", "x" * 20000)

    # Supply reply containing a secret -> must be scrubbed and resume to completion
    await mgr.reply_to_run("run-ask-1", "Use 9000 with key AIzaSyD-1234567890abcdefghijklmnopqrstu")
    for _ in range(40):
        await asyncio.sleep(0.05)
        with Session(eng) as db:
            if db.get(Run, "run-ask-1").status == "completed":
                break

    with Session(eng) as db:
        assert db.get(Run, "run-ask-1").status == "completed"
        tool_msg = db.exec(select(Message).where(Message.session_id == sess_id, Message.role == "tool")).first()
        assert tool_msg is not None
        assert tool_msg.tool_call_id == "call_ask_1"
        assert "AIzaSyD-1234567890" not in tool_msg.content
        assert "[REDACTED_GOOGLE_KEY]" in tool_msg.content


def test_approval_policy_precedence_and_crud_api(tmp_path: Path, monkeypatch):
    eng = create_engine(f"sqlite:///{tmp_path / 'pol.db'}", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(eng)

    import chege_agent.db.database as db_mod
    monkeypatch.setattr(db_mod, "get_db_engine", lambda: eng)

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

    r = client.post("/api/v1/projects", json={"name": "PolicyProj"})
    assert r.status_code == 201
    proj_id = r.json()["project"]["id"]

    # Upsert deny policy for web_fetch
    r = client.put("/api/v1/projects/PolicyProj/policies/web_fetch", json={"action": "deny"})
    assert r.status_code == 200
    assert r.json()["policy"]["action"] == "deny"

    # Reject unknown tool and invalid action
    assert client.put("/api/v1/projects/PolicyProj/policies/no_such_tool", json={"action": "allow"}).status_code == 400
    assert client.put("/api/v1/projects/PolicyProj/policies/web_fetch", json={"action": "yolo"}).status_code == 400

    registry = get_tool_registry()
    web_fetch = registry.get("web_fetch")

    with Session(eng) as db:
        engine_eval = ApprovalEngine(db, proj_id, policy_mode="full_auto", run_id="r1")
        # 1. Project deny blocks even in full_auto
        dec = engine_eval.evaluate(web_fetch, {"url": "https://example.com"})
        assert dec.denied is True

        # 2. Switch project policy to allow, then disable tool globally -> global disable MUST win
        client.put("/api/v1/projects/PolicyProj/policies/web_fetch", json={"action": "allow"})
        governance.update_tool_setting(db, "web_fetch", enabled=False, grant_mode=None)
        dec2 = engine_eval.evaluate(web_fetch, {"url": "https://example.com"})
        assert dec2.requires_approval is True and "disabled" in dec2.reason.lower()

        # 3. Re-enable with prompt_once grant -> global grant MUST win over project allow
        governance.update_tool_setting(db, "web_fetch", enabled=True, grant_mode="prompt_once")
        dec3 = engine_eval.evaluate(web_fetch, {"url": "https://example.com"})
        assert dec3.requires_approval is True and "grant required" in dec3.reason.lower()

    # Delete policy
    assert client.delete("/api/v1/projects/PolicyProj/policies/web_fetch").status_code == 200
    assert client.get("/api/v1/projects/PolicyProj/policies").json()["policies"] == []


def test_settings_init_directories_creates_var_layout_with_0700(tmp_path: Path):
    s = Settings(
        data_dir=tmp_path / "var" / "data",
        workdir=tmp_path / "var" / "workdir",
        logs_dir=tmp_path / "var" / "logs",
    )
    s.init_directories()
    assert s.data_dir.is_dir()
    assert s.workdir.is_dir()
    assert s.logs_dir.is_dir()
    assert (s.data_dir.stat().st_mode & 0o777) == 0o700


def test_dockerignore_keeps_webui_vendor_assets():
    lines = Path(".dockerignore").read_text(encoding="utf-8").splitlines()
    spec = pathspec.PathSpec.from_lines("gitignore", lines)
    assert spec.match_file("src/chege_agent/webui/assets/vendor/adminlte.min.css") is False
    assert spec.match_file("var/data/chege.db") is True
    assert spec.match_file(".env") is True
