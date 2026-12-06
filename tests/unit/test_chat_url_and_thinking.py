import asyncio
import json
import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel import Session, select

from chege_agent.agent.run_manager import RunManager
from chege_agent.core.config import get_settings
from chege_agent.db.database import get_db_engine, init_db
from chege_agent.db.models import Message, Project, Run, Session as DBSession
from chege_agent.main import create_app
from chege_agent.providers.base import ChatChunk, InternalMessage, ModelInfo, ModelOptions, Provider
from chege_agent.sandbox.local import LocalSandbox


class _LoopingThenConciseProvider(Provider):
    """First call enters a Qwen3-style thinking loop; second call (think=False) returns cleanly."""

    def __init__(self):
        self.calls: list[ModelOptions] = []

    async def list_models(self) -> list[ModelInfo]:
        return []

    async def stream_chat(self, model: str, messages: list[InternalMessage], tools: list[dict], options: ModelOptions):
        self.calls.append(options)
        if len(self.calls) == 1:
            # Emit a repetitive thinking spiral
            for _ in range(12):
                yield ChatChunk(
                    delta_thinking="Wait, let me check again. So the next step is to create a main.c file with hello world.\n"
                )
        else:
            yield ChatChunk(delta_content="Created the concise response.")


@pytest.mark.asyncio
async def test_unique_chat_url_routes_and_session_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("CHEGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHEGE_WORKDIR", str(tmp_path / "workdir"))
    monkeypatch.setenv("CHEGE_LOGS_DIR", str(tmp_path / "logs"))
    get_settings.cache_clear()
    init_db()

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Create project & session
        p_resp = await client.post("/api/v1/projects", json={"name": "URL Test Project"})
        assert p_resp.status_code == 201
        slug = p_resp.json()["project"]["slug"]

        s_resp = await client.post("/api/v1/sessions", json={"project_slug": slug, "title": "My Chat"})
        assert s_resp.status_code == 201
        session_id = s_resp.json()["session"]["id"]

        # Unique chat URL and project URL should both serve app.html
        chat_page = await client.get(f"/app/c/{session_id}")
        assert chat_page.status_code == 200
        assert "think-select" in chat_page.text
        assert "copy-chat-url-btn" in chat_page.text

        proj_page = await client.get(f"/app/p/{slug}")
        assert proj_page.status_code == 200

        # GET session returns project_slug for direct URL resolution
        detail = await client.get(f"/api/v1/sessions/{session_id}")
        assert detail.status_code == 200
        body = detail.json()
        assert body["project_slug"] == slug
        assert body["project_name"] == "URL Test Project"

        # Seed a message with thinking_ms and verify fork preserves thinking_ms
        with Session(get_db_engine()) as db:
            db.add(Message(
                session_id=session_id,
                role="assistant",
                content="Done",
                thinking="Brief thought",
                thinking_ms=4321,
            ))
            db.commit()

        fork_resp = await client.post(f"/api/v1/sessions/{session_id}/fork", json={"new_title": "Forked"})
        assert fork_resp.status_code == 201
        fork_id = fork_resp.json()["forked_session"]["id"]

        fork_detail = await client.get(f"/api/v1/sessions/{fork_id}")
        assert fork_detail.status_code == 200
        msgs = fork_detail.json()["messages"]
        assert len(msgs) == 1
        assert msgs[0]["thinking_ms"] == 4321


@pytest.mark.asyncio
async def test_run_manager_evades_thinking_loop_and_records_thinking_ms(tmp_path, monkeypatch):
    monkeypatch.setenv("CHEGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHEGE_WORKDIR", str(tmp_path / "workdir"))
    monkeypatch.setenv("CHEGE_LOGS_DIR", str(tmp_path / "logs"))
    get_settings.cache_clear()
    init_db()

    provider = _LoopingThenConciseProvider()
    mgr = RunManager(provider=provider, sandbox_factory=lambda root, slug: LocalSandbox(root))

    with Session(get_db_engine()) as db:
        proj = Project(name="Loop Evasion", slug="loop-evasion")
        db.add(proj)
        db.commit()
        db.refresh(proj)

        sess = DBSession(project_id=proj.id, title="Loop Test")
        db.add(sess)
        db.commit()
        db.refresh(sess)

        run = Run(id="run-loop-test", session_id=sess.id, status="running", model="qwen3:4b", provider="ollama")
        db.add(run)
        db.commit()
        session_id = sess.id

    await mgr.start_run(
        run_id="run-loop-test",
        session_id=session_id,
        user_prompt="Write hello world",
        model_name="qwen3:4b",
        max_steps=3,
        policy_mode="auto_edit",
    )
    task = mgr._active_tasks.get("run-loop-test")
    if task:
        await asyncio.wait_for(task, timeout=10.0)

    # First call should have Qwen3-safe thinking sampling (temp >= 0.6),
    # second call should have ollama_think=False after loop detection!
    assert len(provider.calls) == 2
    assert provider.calls[0].temperature >= 0.6
    assert provider.calls[0].top_p >= 0.95
    assert provider.calls[1].ollama_think is False

    with Session(get_db_engine()) as db:
        msgs = list(db.exec(select(Message).where(Message.session_id == session_id, Message.role == "assistant")).all())
        assert len(msgs) == 1
        assert msgs[0].content == "Created the concise response."
        assert msgs[0].thinking_ms is not None and msgs[0].thinking_ms >= 1
        assert msgs[0].thinking is not None
        assert "Thinking interrupted:" in msgs[0].thinking
