from fastapi.testclient import TestClient

import chege_agent
from chege_agent.main import create_app
from chege_agent.version import __version__, get_build_info


def test_init_version_matches_canonical_version():
    assert chege_agent.__version__ == __version__


def test_get_build_info_reads_env_vars(monkeypatch):
    get_build_info.cache_clear()
    monkeypatch.setenv("CHEGE_GIT_COMMIT", "abcdef1234567890abcdef1234567890abcdef12")
    monkeypatch.setenv("CHEGE_GIT_COMMIT_TIME", "2026-12-06T10:00:00+00:00")
    monkeypatch.setenv("CHEGE_BUILD_TIME", "2026-12-06T10:05:00Z")

    info = get_build_info()
    assert info["version"] == __version__
    assert info["git_commit"] == "abcdef1234567890abcdef1234567890abcdef12"
    assert info["git_commit_short"] == "abcdef1"
    assert info["git_commit_time"] == "2026-12-06T10:00:00+00:00"
    assert info["build_time"] == "2026-12-06T10:05:00Z"
    get_build_info.cache_clear()


def test_healthz_includes_build_info_and_html_cache_headers(tmp_path, monkeypatch):
    get_build_info.cache_clear()
    monkeypatch.setenv("CHEGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHEGE_WORKDIR", str(tmp_path / "workdir"))
    monkeypatch.setenv("CHEGE_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("CHEGE_GIT_COMMIT", "1234567890abcdef1234567890abcdef12345678")
    monkeypatch.setenv("CHEGE_GIT_COMMIT_TIME", "2026-12-06T11:00:00+00:00")
    from chege_agent.core.config import get_settings
    get_settings.cache_clear()

    client = TestClient(create_app())
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["version"] == __version__
    assert body["git_commit_short"] == "1234567"
    assert body["git_commit_time"] == "2026-12-06T11:00:00+00:00"

    html_resp = client.get("/app")
    assert html_resp.status_code == 200
    assert "no-store" in html_resp.headers.get("cache-control", "")
    get_build_info.cache_clear()
