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


def test_parse_text_tool_calls_handles_leading_json_with_trailing_prose(tmp_path):
    """Models like qwen2.5-coder:7b sometimes emit raw JSON tool calls followed by prose."""
    mgr = RunManager(provider=_LoopingThenConciseProvider(), sandbox_factory=lambda root, slug: LocalSandbox(root))
    raw = (
        '{"name": "list_files", "arguments": {}}\n\n'
        "Let's proceed step-by-step:\n1. Check Existing Files:\nBefore creating new files..."
    )
    parsed = mgr._parse_text_tool_calls(raw)
    assert len(parsed) == 1
    assert parsed[0]["function"]["name"] == "list_files"
    assert parsed[0]["function"]["arguments"] == {}

    # Leading prose + bare JSON and leading prose + fenced JSON must also parse
    parsed_prose = mgr._parse_text_tool_calls('Sure! Let me check:\n\n{"name": "list_files", "arguments": {}}')
    assert len(parsed_prose) == 1
    assert parsed_prose[0]["function"]["name"] == "list_files"

    parsed_fenced = mgr._parse_text_tool_calls('Let me inspect:\n```json\n{"name": "list_files", "arguments": {}}\n```')
    assert len(parsed_fenced) == 1
    assert parsed_fenced[0]["function"]["name"] == "list_files"

    # Unregistered tool names must still be ignored
    ignored = mgr._parse_text_tool_calls('{"name": "not_a_real_tool", "arguments": {}}\nHello')
    assert ignored == []


@pytest.mark.asyncio
async def test_model_catalog_and_image_upload_media_flow(tmp_path, monkeypatch):
    import base64
    from chege_agent.agent.context import ContextBuilder
    from chege_agent.providers.base import model_supports_vision
    from chege_agent.tools.registry import ToolRegistry

    monkeypatch.setenv("CHEGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHEGE_WORKDIR", str(tmp_path / "workdir"))
    monkeypatch.setenv("CHEGE_LOGS_DIR", str(tmp_path / "logs"))
    get_settings.cache_clear()
    init_db()

    # Vision model detection (including gemma3:1b text-only exclusion)
    assert model_supports_vision("qwen2.5vl:3b") is True
    assert model_supports_vision("gemma3:4b") is True
    assert model_supports_vision("gemma3:1b") is False
    assert model_supports_vision("gpt-4o") is True
    assert model_supports_vision("qwen2.5-coder:7b") is False
    assert model_supports_vision("qwen3:8b") is False

    # inspect_image registered in ToolRegistry
    reg = ToolRegistry()
    assert reg.get("inspect_image") is not None

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        cat = await client.get("/api/v1/models/catalog")
        assert cat.status_code == 200
        cat_body = cat.json()
        gguf_ids = {m["id"] for m in cat_body["models"]}
        assert "qwen3-8b-q4km" in gguf_ids
        assert "qwen3-4b-q4km" in gguf_ids
        ollama_tags = {m["tag"] for m in cat_body["ollama_models"]}
        assert {"qwen3:8b", "qwen2.5-coder:7b", "granite3.2:8b", "qwen3:4b", "llama3.1:8b", "qwen2.5vl:3b"}.issubset(ollama_tags)

        p_resp = await client.post("/api/v1/projects", json={"name": "Vision Proj"})
        assert p_resp.status_code == 201
        slug = p_resp.json()["project"]["slug"]

        # 1x1 PNG bytes
        png_bytes = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
        )
        data_url = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")

        up_resp = await client.post(
            "/api/v1/files/upload",
            json={"project_slug": slug, "filename": "error.png", "mime_type": "image/png", "data_base64": data_url},
        )
        assert up_resp.status_code == 200
        att = up_resp.json()["attachment"]
        assert att["path"].startswith(".chege/uploads/")
        assert att["mime_type"] == "image/png"

        # Invalid MIME rejected
        bad_svg = "data:image/svg+xml;base64," + base64.b64encode(b"<svg/>").decode("ascii")
        bad_resp = await client.post(
            "/api/v1/files/upload",
            json={"project_slug": slug, "filename": "evil.svg", "mime_type": "image/svg+xml", "data_base64": bad_svg},
        )
        assert bad_resp.status_code == 400

        # Spoofed non-image bytes labeled image/png rejected by magic-byte check
        spoofed = "data:image/png;base64," + base64.b64encode(b"<html>not a png</html>").decode("ascii")
        spoof_resp = await client.post(
            "/api/v1/files/upload",
            json={"project_slug": slug, "filename": "fake.png", "mime_type": "image/png", "data_base64": spoofed},
        )
        assert spoof_resp.status_code == 400

        # Media endpoint serves uploaded image back
        media_resp = await client.get("/api/v1/files/media", params={"project_slug": slug, "path": att["path"]})
        assert media_resp.status_code == 200
        assert media_resp.headers["content-type"].startswith("image/png")
        assert media_resp.content == png_bytes

        # ContextBuilder attaches image bytes + workspace path note
        with Session(get_db_engine()) as db:
            proj = db.exec(select(Project).where(Project.slug == slug)).first()
            sess = DBSession(project_id=proj.id, title="Vision Thread")
            db.add(sess)
            db.commit()
            db.refresh(sess)
            msg = Message(
                session_id=sess.id,
                role="user",
                content="What is in this screenshot?",
                media_json=json.dumps([att]),
            )
            ctx = ContextBuilder(get_settings().project_root(slug), proj, sess)
            assembled = ctx.assemble_messages([msg], "system")
            user_m = assembled[-1]
            assert att["path"] in user_m.content
            assert user_m.images is not None and len(user_m.images) == 1
            assert user_m.images[0]["mime_type"] == "image/png"
