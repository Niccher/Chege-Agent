import asyncio
import json
from pathlib import Path
from typing import AsyncIterator

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, Session, create_engine, select

from chege_agent.agent.run_manager import RunManager
from chege_agent.core.config import get_settings
from chege_agent.db.models import Event, Message, Project, Run, SandboxEvent, Session as DBSession, ToolCall
from chege_agent.main import create_app
from chege_agent.providers.base import ChatChunk, InternalMessage, ModelInfo, ModelOptions, Provider
from chege_agent.sandbox.docker import DockerSandbox, record_sandbox_event, validate_base_image_name
from chege_agent.sandbox.local import LocalSandbox


class _TwoApprovalProvider(Provider):
    """Turn 1 emits two high-risk run_command calls; Turn 2 confirms both outputs arrived."""

    def __init__(self):
        self.calls = 0
        self.seen_histories: list[list[InternalMessage]] = []

    async def list_models(self) -> list[ModelInfo]:
        return []

    async def stream_chat(
        self,
        model: str,
        messages: list[InternalMessage],
        tools: list[dict],
        options: ModelOptions,
    ) -> AsyncIterator[ChatChunk]:
        self.calls += 1
        self.seen_histories.append(list(messages))
        if self.calls == 1:
            yield ChatChunk(
                delta_content="",
                tool_calls=[
                    {"id": "tc_one", "type": "function", "function": {"name": "run_command", "arguments": json.dumps({"command": "echo FIRST_OK"})}},
                    {"id": "tc_two", "type": "function", "function": {"name": "run_command", "arguments": json.dumps({"command": "echo SECOND_OK"})}},
                ],
                finish_reason="tool_calls",
            )
        else:
            yield ChatChunk(delta_content="Both sequential commands completed.", finish_reason="stop")


@pytest.mark.asyncio
async def test_sequential_approvals_never_collide_and_wait_for_finish(tmp_path: Path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'seq.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr("chege_agent.agent.run_manager.get_db_engine", lambda: engine)
    workdir = tmp_path / "workdir"
    (workdir / "proj").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CHEGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHEGE_WORKDIR", str(workdir))
    monkeypatch.setenv("CHEGE_LOGS_DIR", str(tmp_path / "logs"))
    get_settings.cache_clear()

    provider = _TwoApprovalProvider()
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
        run = Run(id="run-seq-1", session_id=sess.id, model="m", policy_mode="ask_all", status="running")
        db.add(run)
        db.commit()
        sess_id = sess.id

    rm = RunManager(provider=provider, sandbox_factory=lambda root, slug: LocalSandbox(root))
    await rm.start_run("run-seq-1", sess_id, "Run two commands", "m", policy_mode="ask_all")
    await asyncio.wait_for(rm._active_tasks["run-seq-1"], timeout=5)

    # 1. Run must pause in awaiting_approval and emit ONLY 1 pending approval card (1 of 2)
    with Session(engine) as db:
        assert db.get(Run, "run-seq-1").status == "awaiting_approval"
        approval_evts = db.exec(
            select(Event).where(Event.run_id == "run-seq-1", Event.event_type == "tool.approval_required").order_by(Event.seq.asc())
        ).all()
        assert len(approval_evts) == 1
        payload1 = json.loads(approval_evts[0].payload_json)
        assert len(payload1["pending"]) == 1
        assert payload1["queue_total"] == 2
        tc1_id = payload1["pending"][0]["id"]

    # 2. Approve Card 1 -> executes FIRST_OK, does NOT call LLM yet, emits ONLY Card 2
    await rm.continue_run("run-seq-1", [{"id": tc1_id, "action": "approve"}], "m", policy_mode="ask_all")
    await asyncio.wait_for(rm._active_tasks["run-seq-1"], timeout=5)
    assert provider.calls == 1  # LLM NOT called prematurely before Card 2 is resolved!

    with Session(engine) as db:
        assert db.get(Run, "run-seq-1").status == "awaiting_approval"
        approval_evts = db.exec(
            select(Event).where(Event.run_id == "run-seq-1", Event.event_type == "tool.approval_required").order_by(Event.seq.asc())
        ).all()
        assert len(approval_evts) == 2
        payload2 = json.loads(approval_evts[1].payload_json)
        assert len(payload2["pending"]) == 1
        assert payload2["queue_index"] == 2
        assert payload2["queue_total"] == 2
        tc2_id = payload2["pending"][0]["id"]
        assert tc2_id != tc1_id

    # 3. Approve Card 2 -> executes SECOND_OK, then resumes LLM loop with BOTH results
    await rm.continue_run("run-seq-1", [{"id": tc2_id, "action": "approve"}], "m", policy_mode="ask_all")
    await asyncio.wait_for(rm._active_tasks["run-seq-1"], timeout=5)

    assert provider.calls == 2
    with Session(engine) as db:
        assert db.get(Run, "run-seq-1").status == "completed"
        tool_msgs = db.exec(
            select(Message).where(Message.session_id == sess_id, Message.role == "tool").order_by(Message.created_at.asc())
        ).all()
        assert len(tool_msgs) == 2
        assert "FIRST_OK" in tool_msgs[0].content
        assert "SECOND_OK" in tool_msgs[1].content


def test_validate_base_image_and_sandboxes_api(tmp_path: Path, monkeypatch):
    import chege_agent.db.database as db_mod

    assert validate_base_image_name("fedora:41") == "fedora:41"
    assert validate_base_image_name("rockylinux:9-minimal") == "rockylinux:9-minimal"
    assert validate_base_image_name("alpine:3.21") == "alpine:3.21"
    with pytest.raises(ValueError):
        validate_base_image_name("bad image; rm -rf /")

    monkeypatch.setenv("CHEGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHEGE_WORKDIR", str(tmp_path / "workdir"))
    monkeypatch.setenv("CHEGE_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("CHEGE_SANDBOX_BACKEND", "local")
    get_settings.cache_clear()
    db_mod._engine = None

    with TestClient(create_app()) as client:
        r_proj = client.post(
            "/api/v1/projects",
            json={"name": "Fedora App", "sandbox_base_image": "fedora:41"},
        )
        assert r_proj.status_code == 201
        proj = r_proj.json()["project"]
        assert json.loads(proj["settings_json"])["sandbox_base_image"] == "fedora:41"

        record_sandbox_event(
            project_slug=proj["slug"],
            session_id="sess-123",
            run_id="run-456",
            action="image.built",
            container_name=f"chege-agent-sandbox-{proj['slug']}",
            image_tag=f"chege-agent-sandbox-img-{proj['slug']}:latest",
            base_image="fedora:41",
            manager="dnf",
            packages=["gcc", "gcc-c++"],
            status="ok",
            duration_ms=4200,
            details="Installed (dnf): gcc, gcc-c++",
        )

        r_ev = client.get("/api/v1/sandboxes/events", params={"project_slug": proj["slug"]})
        assert r_ev.status_code == 200
        evts = r_ev.json()["events"]
        assert len(evts) == 1
        assert evts[0]["action"] == "image.built"
        assert evts[0]["manager"] == "dnf"
        assert evts[0]["packages"] == ["gcc", "gcc-c++"]
        assert evts[0]["session_id"] == "sess-123"

        r_sbx = client.get("/api/v1/sandboxes")
        assert r_sbx.status_code == 200
        body = r_sbx.json()
        assert len(body["presets"]) >= 4
        assert any(p["image"] == "fedora:41" for p in body["presets"])
    db_mod._engine = None


@pytest.mark.asyncio
async def test_docker_sandbox_supports_dnf_apk_auto_and_bootstrap(tmp_path: Path):
    built_dockerfiles: list[tuple[str, str]] = []

    class _FakeImages:
        def __init__(self):
            self.tags = set()

        def get(self, tag):
            from docker.errors import ImageNotFound
            if tag not in self.tags:
                raise ImageNotFound("missing")
            return object()

        def build(self, fileobj=None, tag="", **kwargs):
            df = fileobj.read().decode("utf-8")
            built_dockerfiles.append((tag, df))
            self.tags.add(tag)
            return object(), [{"stream": f"Built {tag}\n"}]

    class _FakeContainer:
        status = "running"
        name = "chege-agent-sandbox-rpm-proj"
        def start(self): pass
        def remove(self, force=True): pass

    class _FakeContainers:
        def get(self, name):
            from docker.errors import NotFound
            raise NotFound("missing")

        def create(self, **kwargs):
            return _FakeContainer()

    class _FakeClient:
        images = _FakeImages()
        containers = _FakeContainers()

    sbx = DockerSandbox(tmp_path, "rpm-proj", image="fedora:41")
    sbx._client = _FakeClient()
    code, out, err = await sbx.install_packages("dnf", ["gcc", "make"])
    assert code == 0, err
    assert "Installed (dnf): gcc, make" in out
    # First build = automatic bootstrap layer from fedora:41; second = dnf install
    assert len(built_dockerfiles) == 2
    assert "FROM fedora:41" in built_dockerfiles[0][1]
    assert 'LABEL chege.base_image="fedora:41"' in built_dockerfiles[0][1]
    assert "10001" in built_dockerfiles[0][1]
    assert "dnf install -y gcc make" in built_dockerfiles[1][1]


def test_remove_container_matches_mixed_case_slug_from_lowercased_image_tag(tmp_path: Path):
    """Clicking Reset on derived image 'chege-agent-sandbox-img-wow-c-and-cpp:latest'
    must still find and remove mixed-case container 'chege-agent-sandbox-Wow-c-and-cpp'.
    """
    removed = []

    class _FakeContainer:
        name = "chege-agent-sandbox-Wow-c-and-cpp"

        def remove(self, force=True):
            removed.append((self.name, force))

    class _FakeContainers:
        def get(self, name):
            from docker.errors import NotFound
            raise NotFound("exact case miss")

        def list(self, all=True):
            return [_FakeContainer()]

    class _FakeClient:
        containers = _FakeContainers()

    sbx = DockerSandbox(tmp_path, "wow-c-and-cpp", container_prefix="chege-agent-sandbox")
    sbx._client = _FakeClient()
    assert sbx.remove_container(reason="reset test") is True
    assert removed == [("chege-agent-sandbox-Wow-c-and-cpp", True)]
