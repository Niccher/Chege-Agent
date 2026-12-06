import sys
from pathlib import Path
import pytest

from backend.app import cli
from backend.app.core.config import _default_base_dir
from backend.app.sandbox.docker import DockerSandbox
from backend.app.version import __version__


def test_cli_version_output(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    captured = capsys.readouterr()
    assert f"chege-agent {__version__}" in captured.out


def test_cli_logs_reads_app_and_llama_logs(tmp_path, monkeypatch, capsys):
    logs_dir = tmp_path / "logs"
    llama_dir = tmp_path / ".llamacpp"
    logs_dir.mkdir()
    llama_dir.mkdir()
    (logs_dir / "chege-agent.log").write_text("line1\napp-ok\n", encoding="utf-8")
    (llama_dir / "llama-server.log").write_text("llama-ready\n", encoding="utf-8")

    monkeypatch.setenv("CHEGE_LOGS_DIR", str(logs_dir))
    monkeypatch.setenv("CHEGE_LLAMACPP_HOME", str(llama_dir))

    rc = cli.main(["logs", "--all", "-n", "10"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[app] app-ok" in out
    assert "[llama] llama-ready" in out


def test_base_dir_supports_pyinstaller_meipass(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert _default_base_dir() == tmp_path


def test_docker_sandbox_supports_env_daemon_mode(tmp_path, monkeypatch):
    called = {"from_env": False, "pinged": False}

    class FakeClient:
        def ping(self):
            called["pinged"] = True

    class FakeDocker:
        @staticmethod
        def from_env(timeout=30):
            called["from_env"] = True
            return FakeClient()

    monkeypatch.setitem(sys.modules, "docker", FakeDocker)
    sbx = DockerSandbox(tmp_path, "demo", docker_host="env")
    sbx._get_client()
    assert called == {"from_env": True, "pinged": True}
