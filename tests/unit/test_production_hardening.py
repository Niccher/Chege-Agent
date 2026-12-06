from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import pytest
from sqlmodel import SQLModel, Session, create_engine, select

from backend.app.agent.checkpoints import CheckpointManager
from backend.app.agent.context import ContextBuilder
from backend.app.db.models import Message, Project, Run, Session as DBSession, ToolCall, ToolGrant
from backend.app.events.manager import EventManager
from backend.app.sandbox.local import LocalSandbox
from backend.app.tools import governance
from backend.app.tools.base import ToolContext
from backend.app.tools.file_tools import ReadFileInput, ReadFileTool


def _make_db(tmp_path: Path):
    eng = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    SQLModel.metadata.create_all(eng)
    return eng


def test_checkpoint_create_is_nondestructive_and_revert_succeeds(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=repo, check=True, capture_output=True)

    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Leave an untracked file to ensure create_checkpoint doesn't stage it.
    (repo / "draft.txt").write_text("draft\n", encoding="utf-8")

    eng = _make_db(tmp_path)
    with Session(eng) as db:
        proj = Project(name="Demo", slug="demo")
        db.add(proj)
        db.commit()
        db.refresh(proj)
        sess = DBSession(project_id=proj.id)
        db.add(sess)
        db.commit()
        db.refresh(sess)
        run = Run(session_id=sess.id)
        db.add(run)
        db.commit()
        db.refresh(run)

        sha = CheckpointManager.create_checkpoint(repo, run.id, proj.id, db)
        assert sha is not None

    # Ensure user's git staging index was NOT mutated by create_checkpoint.
    status_after_cp = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout
    assert "?? draft.txt" in status_after_cp

    # Mutate tracked file and revert to checkpoint.
    (repo / "app.py").write_text("print('broken')\n", encoding="utf-8")
    assert CheckpointManager.revert_run(repo, sha) is True
    assert (repo / "app.py").read_text(encoding="utf-8") == "print('v1')\n"

    # Invalid flag-like ref must be rejected.
    assert CheckpointManager.revert_run(repo, "--help") is False


def test_governance_has_grant_handles_naive_and_aware_expires_at(tmp_path):
    eng = _make_db(tmp_path)
    with Session(eng) as db:
        proj = Project(name="P", slug="p")
        db.add(proj)
        db.commit()
        db.refresh(proj)
        sess = DBSession(project_id=proj.id)
        db.add(sess)
        db.commit()
        db.refresh(sess)
        run = Run(session_id=sess.id)
        db.add(run)
        db.commit()
        db.refresh(run)

        # Insert a naive timestamp directly via SQL (simulating legacy SQLite / Postgres rows).
        from sqlalchemy import text
        naive_future = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(tzinfo=None).isoformat(sep=" ")
        now_iso = datetime.now(timezone.utc).isoformat(sep=" ")
        db.exec(
            text(
                "INSERT INTO tool_grants (id, run_id, tool_name, scope, status, created_at, expires_at) "
                "VALUES ('g1', :rid, 'run_command', 'run', 'granted', :created, :expires)"
            ).bindparams(rid=run.id, created=now_iso, expires=naive_future)
        )
        db.commit()
        assert governance.has_grant(db, run.id, "run_command") is True


def test_context_builder_drops_orphaned_leading_tool_messages(tmp_path):
    proj = Project(name="Demo", slug="demo")
    sess = DBSession(project_id=proj.id)
    builder = ContextBuilder(tmp_path, proj, sess, max_budget=1600)

    # Create a large assistant(tool_calls) message that will exceed budget while
    # the short trailing tool + user messages fit.
    history = [
        Message(session_id=sess.id, role="user", content="x" * 6000),
        Message(session_id=sess.id, role="assistant", content="y" * 6000, tool_calls_json='[{"id":"c1"}]'),
        Message(session_id=sess.id, role="tool", tool_call_id="c1", tool_name="read_file", content="ok"),
        Message(session_id=sess.id, role="user", content="next question"),
    ]
    assembled = builder.assemble_messages(history, "system prompt", reserve_for_completion=200)
    non_system = [m for m in assembled if m.role != "system"]
    assert non_system
    assert non_system[0].role != "tool"


@pytest.mark.asyncio
async def test_local_sandbox_does_not_leak_host_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("CHEGE_OPENAI_API_KEY", "sk-secret123456789012345678901234")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:pw@host/db")
    sandbox = LocalSandbox(tmp_path)
    code, stdout, _ = await sandbox.execute("env")
    assert code == 0
    assert "CHEGE_OPENAI_API_KEY" not in stdout
    assert "DATABASE_URL" not in stdout


@pytest.mark.asyncio
async def test_read_file_and_event_manager_scrub_secrets(tmp_path):
    (tmp_path / ".env").write_text("CHEGE_GEMINI_API_KEY=AIzaSyD-1234567890abcdefghijklmnopqrstu\n", encoding="utf-8")
    eng = _make_db(tmp_path)
    with Session(eng) as db:
        proj = Project(name="P", slug="p")
        db.add(proj)
        db.commit()
        db.refresh(proj)
        sess = DBSession(project_id=proj.id)
        db.add(sess)
        db.commit()
        db.refresh(sess)
        run = Run(session_id=sess.id)
        db.add(run)
        db.commit()
        db.refresh(run)

        ctx = ToolContext(
            project_slug="p",
            workspace_root=tmp_path,
            session_id=sess.id,
            run_id=run.id,
            sandbox=LocalSandbox(tmp_path),
            db=db,
        )
        res = await ReadFileTool().run(ctx, ReadFileInput(path=".env"))
        assert "AIzaSyD-1234567890" not in res.content
        assert "[REDACTED_" in res.content

        mgr = EventManager()
        evt = await mgr.emit(db, run.id, "tool.completed", {"result": "token=hf_1234567890abcdefghijklmnopqrstuvwx"})
        assert "hf_1234567890" not in evt.payload_json
        assert "[REDACTED_" in evt.payload_json
