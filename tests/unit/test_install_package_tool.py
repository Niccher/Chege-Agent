from pathlib import Path
from types import SimpleNamespace
import pytest

from chege_agent.sandbox.base import BaseSandbox
from chege_agent.sandbox.docker import DockerSandbox
from chege_agent.tools.base import RiskLevel, ToolContext
from chege_agent.tools.exec_tools import InstallPackageInput, InstallPackageTool
from chege_agent.tools.registry import ToolRegistry


class _FakeSandbox(BaseSandbox):
    def __init__(self):
        self.calls = []

    async def execute(self, command, cwd=".", env=None, timeout=60):
        return (0, "", "")

    async def execute_stream(self, command, cwd=".", env=None, timeout=60):
        yield ""

    async def start_process(self, command, name, cwd="."):
        return "p1"

    async def read_process_output(self, process_id, since_line=0):
        return []

    async def kill_process(self, process_id):
        return True

    async def list_processes(self):
        return []

    async def install_packages(self, manager, packages, timeout=300):
        self.calls.append((manager, list(packages)))
        return (0, f"Installed {manager}: {', '.join(packages)}", "")


def test_install_package_tool_registered_with_exec_risk():
    reg = ToolRegistry()
    tool = reg.get("install_package")
    assert tool is not None
    assert tool.risk == RiskLevel.EXEC


@pytest.mark.asyncio
async def test_install_package_tool_validates_names_and_calls_sandbox(tmp_path: Path):
    sbx = _FakeSandbox()
    tool = InstallPackageTool()
    ctx = ToolContext(workspace_root=tmp_path, sandbox=sbx, project_slug="demo", session_id="s1", run_id="r1", db=None)

    ok = await tool.run(ctx, InstallPackageInput(manager="apt", packages=["gcc", "g++", "build-essential"]))
    assert not ok.is_error
    assert sbx.calls == [("apt", ["gcc", "g++", "build-essential"])]

    for bad_pkg in ["; rm -rf /", "--force-yes", "$(whoami)", "http://evil.com/a.deb", "../etc"]:
        res = await tool.run(ctx, InstallPackageInput(manager="apt", packages=[bad_pkg]))
        assert res.is_error
        assert "Invalid or unsafe" in res.content

    bad_mgr = await tool.run(ctx, InstallPackageInput(manager="cargo", packages=["ripgrep"]))
    assert bad_mgr.is_error


@pytest.mark.asyncio
async def test_docker_sandbox_install_packages_builds_layer_and_recreates_hardened_container(tmp_path: Path):
    build_calls = []
    create_calls = []
    removed = []

    class FakeContainer:
        status = "running"

        def remove(self, force=False):
            removed.append(force)

        def start(self):
            pass

    class FakeImages:
        def __init__(self):
            self.tags = set()

        def get(self, tag):
            if tag in self.tags:
                return SimpleNamespace(tags=[tag])
            from docker.errors import ImageNotFound
            raise ImageNotFound(tag)

        def build(self, *, fileobj, tag, rm, forcerm, timeout):
            dockerfile = fileobj.read().decode("utf-8")
            build_calls.append((tag, dockerfile))
            self.tags.add(tag)
            return SimpleNamespace(tags=[tag]), [{"stream": "Successfully built\n"}]

    class FakeContainers:
        def __init__(self):
            self.exists = True

        def get(self, name):
            if self.exists:
                self.exists = False
                return FakeContainer()
            from docker.errors import NotFound
            raise NotFound(name)

        def create(self, **kwargs):
            create_calls.append(kwargs)
            return FakeContainer()

    fake_client = SimpleNamespace(images=FakeImages(), containers=FakeContainers())
    sbx = DockerSandbox(workspace_root=tmp_path, project_slug="Wow-c-and-cpp")
    sbx._client = fake_client

    code, out, err = await sbx.install_packages("apt", ["gcc", "g++"])
    assert code == 0, err
    assert "Installed (apt): gcc, g++" in out
    assert len(build_calls) == 1
    tag, dockerfile = build_calls[0]
    assert "wow-c-and-cpp" in tag
    assert "apt-get install -y --no-install-recommends gcc g++" in dockerfile
    assert "USER 10001:10001" in dockerfile
    assert removed == [True]
    assert len(create_calls) == 1
    # Verify all hardening invariants remain intact on recreated container
    created = create_calls[0]
    assert created["image"] == tag
    assert created["network_mode"] == "none"
    assert created["read_only"] is True
    assert created["cap_drop"] == ["ALL"]
    assert created["user"] == "10001:10001"
