from pathlib import Path
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, create_engine

from chege_agent.core.config import get_settings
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
    get_settings.cache_clear()

    engine = create_engine(f"sqlite:///{data_dir / 'notif.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr("chege_agent.db.database.get_db_engine", lambda: engine)
    return TestClient(create_app())


def test_notifications_crud_read_unread_counts_and_page(tmp_path: Path, monkeypatch):
    client = _setup_client(tmp_path, monkeypatch)

    # /notifications HTML page is served with no-store
    page = client.get("/notifications")
    assert page.status_code == 200
    assert "no-store" in page.headers.get("cache-control", "")
    assert "Notifications" in page.text

    # Create two notifications
    r1 = client.post(
        "/api/v1/notifications",
        json={
            "title": "Run Timeout",
            "message": "Run exceeded 60s",
            "kind": "warning",
            "source": "run_manager",
            "page": "/app",
            "project_slug": "demo",
            "details": {"elapsed_ms": 60000},
        },
    )
    assert r1.status_code == 201
    n1 = r1.json()["notification"]
    assert r1.json()["unread_count"] == 1
    assert r1.json()["read_count"] == 0

    r2 = client.post(
        "/api/v1/notifications",
        json={"message": "Saved settings", "kind": "success", "source": "settings", "page": "/settings"},
    )
    assert r2.status_code == 201
    n2 = r2.json()["notification"]
    assert r2.json()["unread_count"] == 2
    assert r2.json()["total_count"] == 2

    # Mark first as read -> 1 unread, 1 read
    p1 = client.patch(f"/api/v1/notifications/{n1['id']}", json={"is_read": True})
    assert p1.status_code == 200
    assert p1.json()["unread_count"] == 1
    assert p1.json()["read_count"] == 1
    assert p1.json()["notification"]["read_at"] is not None

    # Filter unread only + search
    unread_res = client.get("/api/v1/notifications?status=unread").json()
    assert len(unread_res["notifications"]) == 1
    assert unread_res["notifications"][0]["id"] == n2["id"]

    search_res = client.get("/api/v1/notifications?q=exceeded").json()
    assert len(search_res["notifications"]) == 1
    assert search_res["notifications"][0]["details"]["elapsed_ms"] == 60000

    # Mark all read -> 0 unread, 2 read
    ra = client.post("/api/v1/notifications/read-all")
    assert ra.status_code == 200
    assert ra.json()["unread_count"] == 0
    assert ra.json()["read_count"] == 2

    # Delete one, then clear remaining
    d1 = client.delete(f"/api/v1/notifications/{n1['id']}")
    assert d1.status_code == 200
    assert d1.json()["total_count"] == 1

    clr = client.delete("/api/v1/notifications?scope=all")
    assert clr.status_code == 200
    assert clr.json()["total_count"] == 0
