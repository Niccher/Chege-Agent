import sys

import pytest

from chege_agent.sandbox.docker import DockerSandbox, DockerSandboxError
from chege_agent.security.paths import PathEscapeError


def test_docker_sandbox_maps_cwd_inside_workspace(tmp_path):
    sandbox = DockerSandbox(tmp_path, "demo")

    assert sandbox.container_name == "chege-agent-sandbox-demo"
    assert sandbox.image == "chege-agent-sandbox-polyglot:latest"
    assert sandbox._workdir(".") == "/workspace"
    assert sandbox._workdir("src/app") == "/workspace/src/app"
    with pytest.raises(PathEscapeError):
        sandbox._workdir("../outside")


def test_docker_sandbox_uses_isolated_container_prefix(tmp_path):
    sandbox = DockerSandbox(tmp_path, "demo", container_prefix="chege-agent-local-sandbox")
    assert sandbox.container_name == "chege-agent-local-sandbox-demo"


@pytest.mark.asyncio
async def test_docker_sandbox_fails_loudly_when_proxy_is_unreachable(tmp_path, monkeypatch):
    class FakeDocker:
        class DockerClient:
            def __init__(self, *args, **kwargs):
                raise RuntimeError("proxy down")

    monkeypatch.setitem(sys.modules, "docker", FakeDocker)
    sandbox = DockerSandbox(tmp_path, "demo", docker_host="tcp://bad-proxy:2375")

    with pytest.raises(DockerSandboxError, match="proxy down"):
        await sandbox._ensure_container()


def test_docker_sandbox_creates_container_with_valid_kwargs_and_host_path(tmp_path):
    from docker.errors import NotFound

    created_kwargs = {}

    class FakeContainer:
        status = "created"
        started = False

        def start(self):
            self.started = True
            self.status = "running"

    class FakeContainers:
        def get(self, name):
            raise NotFound("not found")

        def create(self, **kwargs):
            created_kwargs.update(kwargs)
            return FakeContainer()

    class FakeClient:
        containers = FakeContainers()

    host_dir = tmp_path / "host-workdir" / "demo"
    host_dir.mkdir(parents=True)
    sandbox = DockerSandbox(tmp_path, "demo", host_workspace_root=host_dir)

    container = sandbox._find_or_create_container(FakeClient())

    assert container.started is True
    assert "host_config" not in created_kwargs
    assert created_kwargs["volumes"] == {str(host_dir.resolve()): {"bind": "/workspace", "mode": "rw"}}
    assert created_kwargs["network_mode"] == "none"
    assert created_kwargs["read_only"] is True
    assert created_kwargs["cap_drop"] == ["ALL"]
