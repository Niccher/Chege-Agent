import asyncio
import json
from pathlib import Path
from typing import AsyncIterator

import pytest
from sqlmodel import SQLModel, Session, create_engine, select

from chege_agent.agent.run_manager import RunManager
from chege_agent.db.models import Message, Project, Run, Session as DBSession
from chege_agent.main import _mark_orphaned_runs_interrupted
from chege_agent.providers.base import ChatChunk, InternalMessage, ModelInfo, ModelOptions, Provider
from chege_agent.sandbox.local import LocalSandbox


class _SimpleProvider(Provider):
    async def list_models(self) -> list[ModelInfo]:
        return []

    async def stream_chat(
        self,
        model: str,
        messages: list[InternalMessage],
        tools: list[dict],
        options: ModelOptions,
    ) -> AsyncIterator[ChatChunk]:
        yield ChatChunk(delta_content="Resumed and completed.")


def _setup_db(tmp_path: Path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'resume.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr("chege_agent.agent.run_manager.get_db_engine", lambda: engine)
    monkeypatch.setattr("chege_agent.main.get_db_engine", lambda: engine)
    workdir = tmp_path / "workdir"
    (workdir / "proj").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CHEGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHEGE_WORKDIR", str(workdir))
    monkeypatch.setenv("CHEGE_LOGS_DIR", str(tmp_path / "logs"))
    from chege_agent.core.config import get_settings
    get_settings.cache_clear()
    return engine


def test_startup_orphan_sweep_marks_running_as_interrupted(tmp_path: Path, monkeypatch):
    engine = _setup_db(tmp_path, monkeypatch)
    with Session(engine) as db:
        proj = Project(slug="proj", name="Proj")
        db.add(proj)
        db.commit()
        db.refresh(proj)
        sess = DBSession(project_id=proj.id, title="Main")
        db.add(sess)
        db.commit()
        db.refresh(sess)
        r_run = Run(session_id=sess.id, model="qwen3:4b", status="running")
        r_done = Run(session_id=sess.id, model="qwen3:4b", status="completed")
        db.add(r_run)
        db.add(r_done)
        db.commit()
        r_run_id, r_done_id = r_run.id, r_done.id

    swept = _mark_orphaned_runs_interrupted()
    assert swept == 1
    with Session(engine) as db:
        assert db.get(Run, r_run_id).status == "interrupted"
        assert db.get(Run, r_done_id).status == "completed"


@pytest.mark.asyncio
async def test_resume_run_repairs_orphaned_tool_calls_and_allows_model_override(tmp_path: Path, monkeypatch):
    engine = _setup_db(tmp_path, monkeypatch)
    provider = _SimpleProvider()
    monkeypatch.setattr("chege_agent.providers.factory.get_provider", lambda name=None: provider)

    with Session(engine) as db:
        proj = Project(slug="proj", name="Proj")
        db.add(proj)
        db.commit()
        db.refresh(proj)
        sess = DBSession(project_id=proj.id, title="Main")
        db.add(sess)
        db.commit()
        db.refresh(sess)
        # Simulate an assistant message with an unanswered tool call before crash/cancel
        db.add(
            Message(
                session_id=sess.id,
                role="assistant",
                content="",
                tool_calls_json=json.dumps([
                    {"id": "call_orphan_1", "function": {"name": "run_command", "arguments": {"command": "make"}}}
                ]),
            )
        )
        prev_run = Run(session_id=sess.id, model="qwen3:4b", provider="ollama", status="interrupted")
        done_run = Run(session_id=sess.id, model="qwen3:4b", provider="ollama", status="completed")
        db.add(prev_run)
        db.add(done_run)
        db.commit()
        db.refresh(prev_run)
        db.refresh(done_run)
        prev_id, done_id, sess_id = prev_run.id, done_run.id, sess.id

    rm = RunManager(provider=provider, sandbox_factory=lambda root, slug: LocalSandbox(root))

    # Completed run cannot be resumed
    with pytest.raises(ValueError):
        await rm.resume_run(done_id)

    new_run_id = await rm.resume_run(prev_id, provider_name="gemini", model_name="gemini-2.0-flash")
    assert new_run_id != prev_id

    # Wait for background task to finish
    task = rm._active_tasks.get(new_run_id)
    if task:
        await asyncio.wait_for(task, timeout=5)

    with Session(engine) as db:
        new_run = db.get(Run, new_run_id)
        assert new_run.status == "completed"
        assert new_run.provider == "gemini"
        assert new_run.model == "gemini-2.0-flash"

        tool_msgs = db.exec(
            select(Message).where(Message.session_id == sess_id, Message.role == "tool")
        ).all()
        assert any(m.tool_call_id == "call_orphan_1" for m in tool_msgs)
