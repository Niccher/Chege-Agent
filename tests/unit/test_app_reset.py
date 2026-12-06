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


def test_diff_includes_untracked_files_changed_files_and_recent_commits(tmp_path: Path, monkeypatch):
    import chege_agent.db.database as db_mod
    from fastapi.testclient import TestClient
    from chege_agent.core.config import get_settings
    from chege_agent.main import create_app

    monkeypatch.setenv("CHEGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHEGE_WORKDIR", str(tmp_path / "workdir"))
    monkeypatch.setenv("CHEGE_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("CHEGE_SANDBOX_BACKEND", "local")
    get_settings.cache_clear()
    db_mod._engine = None

    with TestClient(create_app()) as client:
        r_proj = client.post("/api/v1/projects", json={"name": "Diff Demo"})
        assert r_proj.status_code == 201
        slug = r_proj.json()["project"]["slug"]

        new_file = tmp_path / "workdir" / slug / "hello.c"
        new_file.write_text('#include <stdio.h>\nint main() { return 0; }\n', encoding="utf-8")

        r_diff = client.get("/api/v1/files/diff", params={"project_slug": slug})
        assert r_diff.status_code == 200
        body = r_diff.json()
        assert "hello.c" in body["diff"]
        assert "+#include <stdio.h>" in body["diff"]
        assert any(c["path"] == "hello.c" and c["status"] == "untracked" for c in body["changed_files"])
        assert len(body["recent_commits"]) >= 1
    db_mod._engine = None


def test_reset_also_clears_sandbox_events_and_nested_log_dirs(tmp_path: Path, monkeypatch):
    import chege_agent.db.database as db_mod
    from fastapi.testclient import TestClient
    from chege_agent.core.config import get_settings
    from chege_agent.main import create_app
    from chege_agent.sandbox.docker import record_sandbox_event

    monkeypatch.setenv("CHEGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHEGE_WORKDIR", str(tmp_path / "workdir"))
    monkeypatch.setenv("CHEGE_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("CHEGE_SANDBOX_BACKEND", "local")
    get_settings.cache_clear()
    db_mod._engine = None

    nested_log_dir = tmp_path / "logs" / "my-proj"
    nested_log_dir.mkdir(parents=True)
    (nested_log_dir / "run.log").write_text("log line", encoding="utf-8")
    (tmp_path / "logs" / "global_config.json").write_text("{}", encoding="utf-8")

    with TestClient(create_app()) as client:
        record_sandbox_event(project_slug="my-proj", action="container.created", status="ok")
        r = client.post("/api/v1/settings/reset", json={"confirm": "RESET", "clear_logs": True})
        assert r.status_code == 200
        deleted = r.json()["deleted"]
        assert deleted["sandbox_events"] == 1
        assert not nested_log_dir.exists()
        assert (tmp_path / "logs" / "global_config.json").exists()
    db_mod._engine = None
