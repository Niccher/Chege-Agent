from pathlib import Path
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, Session, create_engine, select

from chege_agent.core.config import get_settings
from chege_agent.db.models import Message, Project, Run, Session as DBSession, ToolGrant, ToolSetting
from chege_agent.main import create_app


def _setup_client(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "data"
    workdir = tmp_path / "workdir"
    logs_dir = tmp_path / "logs"
    data_dir.mkdir(parents=True, exist_ok=True)
    workdir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CHEGE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("CHEGE_WORKDIR", str(workdir))
    monkeypatch.setenv("CHEGE_LOGS_DIR", str(logs_dir))
    monkeypatch.setenv("CHEGE_SANDBOX_BACKEND", "local")
    get_settings.cache_clear()

    engine = create_engine(f"sqlite:///{data_dir / 'chege.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr("chege_agent.db.database.get_db_engine", lambda: engine)

    return TestClient(create_app()), engine, data_dir, workdir, logs_dir


def test_reset_app_validates_confirm_and_blocks_active_run(tmp_path: Path, monkeypatch):
    client, engine, _, _, _ = _setup_client(tmp_path, monkeypatch)

    bad = client.post("/api/v1/settings/reset", json={"confirm": "WRONG"})
    assert bad.status_code == 400

    with Session(engine) as db:
        proj = Project(slug="p1", name="P1")
        db.add(proj)
        db.commit()
        db.refresh(proj)
        sess = DBSession(project_id=proj.id, title="Main")
        db.add(sess)
        db.commit()
        db.refresh(sess)
        db.add(Run(session_id=sess.id, model="m", status="running"))
        db.commit()

    blocked = client.post("/api/v1/settings/reset", json={"confirm": "RESET"})
    assert blocked.status_code == 409


def test_reset_app_cleans_db_and_workspaces_and_respects_optional_flags(tmp_path: Path, monkeypatch):
    client, engine, data_dir, workdir, logs_dir = _setup_client(tmp_path, monkeypatch)

    # Create sample project, session, message, completed run, workspace file, settings.json, and log file
    proj_dir = workdir / "demo"
    proj_dir.mkdir(parents=True)
    (proj_dir / "main.c").write_text("int main(){}", encoding="utf-8")
    settings_file = data_dir / "settings.json"
    settings_file.write_text('{"default_provider": "ollama"}', encoding="utf-8")
    log_file = logs_dir / "app.log"
    log_file.write_text("line1\n", encoding="utf-8")

    with Session(engine) as db:
        proj = Project(slug="demo", name="Demo")
        db.add(proj)
        db.commit()
        db.refresh(proj)
        sess = DBSession(project_id=proj.id, title="Main")
        db.add(sess)
        db.commit()
        db.refresh(sess)
        db.add(Message(session_id=sess.id, role="user", content="hi"))
        completed_run = Run(session_id=sess.id, model="m", status="completed")
        db.add(completed_run)
        db.commit()
        db.refresh(completed_run)
        db.add(ToolGrant(run_id=completed_run.id, tool_name="run_command", scope="run"))
        db.add(ToolSetting(tool_name="web_search", enabled=False))
        db.commit()

    # 1. Default clean removes ToolGrant rows, preserves settings.json, ToolSetting, and logs
    r = client.post("/api/v1/settings/reset", json={"confirm": "RESET"})
    assert r.status_code == 200
    d = r.json()["deleted"]
    assert d["projects"] == 1
    assert d["sessions"] == 1
    assert d["runs"] == 1
    assert d["tool_grants"] == 1
    assert d["messages"] == 1
    assert d["workspaces"] == 1
    assert not proj_dir.exists()
    assert settings_file.exists()
    assert log_file.exists()

    with Session(engine) as db:
        assert db.exec(select(Project)).all() == []
        assert db.exec(select(DBSession)).all() == []
        assert db.exec(select(ToolGrant)).all() == []
        assert len(db.exec(select(ToolSetting)).all()) == 1

    # 2. Full clean with reset_settings + clear_logs removes settings.json, ToolSetting, and logs
    r2 = client.post(
        "/api/v1/settings/reset",
        json={"confirm": "RESET", "reset_settings": True, "clear_logs": True},
    )
    assert r2.status_code == 200
    assert r2.json()["deleted"]["settings_cleared"] is True
    assert r2.json()["deleted"]["tool_settings_cleared"] == 1
    assert r2.json()["deleted"]["logs_cleared"] == 1
    assert not settings_file.exists()
    assert not log_file.exists()
    with Session(engine) as db:
        assert db.exec(select(ToolSetting)).all() == []
