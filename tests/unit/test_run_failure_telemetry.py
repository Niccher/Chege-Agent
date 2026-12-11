import asyncio
import json
from pathlib import Path
from typing import AsyncIterator

import httpx
import pytest
from sqlmodel import SQLModel, Session, create_engine, select

from chege_agent.agent.run_manager import RunManager
from chege_agent.db.models import Event, Message, Project, Run, Session as DBSession
from chege_agent.providers.base import ChatChunk, InternalMessage, ModelInfo, ModelOptions, Provider
from chege_agent.sandbox.local import LocalSandbox


class _TimeoutProvider(Provider):
    def __init__(self, exc: Exception, partial_thinking: str = "", partial_content: str = ""):
        self.exc = exc
        self.partial_thinking = partial_thinking
        self.partial_content = partial_content

    async def list_models(self) -> list[ModelInfo]:
        return []

    async def stream_chat(
        self,
        model: str,
        messages: list[InternalMessage],
        tools: list[dict],
        options: ModelOptions,
    ) -> AsyncIterator[ChatChunk]:
        if self.partial_thinking:
            yield ChatChunk(delta_thinking=self.partial_thinking)
            await asyncio.sleep(0.02)
        if self.partial_content:
            yield ChatChunk(delta_content=self.partial_content)
            await asyncio.sleep(0.02)
        raise self.exc


def _setup_run(tmp_path: Path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'telemetry.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr("chege_agent.agent.run_manager.get_db_engine", lambda: engine)
    workdir = tmp_path / "workdir"
    (workdir / "proj").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CHEGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHEGE_WORKDIR", str(workdir))
    monkeypatch.setenv("CHEGE_LOGS_DIR", str(tmp_path / "logs"))
    from chege_agent.core.config import get_settings
    get_settings.cache_clear()

    with Session(engine) as db:
        proj = Project(slug="proj", name="Proj")
        db.add(proj)
        db.commit()
        db.refresh(proj)
        sess = DBSession(project_id=proj.id, title="Main")
        db.add(sess)
        db.commit()
        db.refresh(sess)
        run = Run(session_id=sess.id, model="qwen3:4b", status="running")
        db.add(run)
        db.commit()
        db.refresh(run)
        return engine, sess.id, run.id


@pytest.mark.asyncio
async def test_provider_timeout_emits_telemetry_and_preserves_partial_reasoning(tmp_path: Path, monkeypatch):
    engine, session_id, run_id = _setup_run(tmp_path, monkeypatch)
    provider = _TimeoutProvider(
        httpx.ReadTimeout(""),
        partial_thinking="Let me design main.c first...",
        partial_content="Working on it...",
    )
    monkeypatch.setattr("chege_agent.providers.factory.get_provider", lambda name=None: provider)
    rm = RunManager(provider=provider, sandbox_factory=lambda root, slug: LocalSandbox(root))
    await rm._execute_loop(
        run_id=run_id,
        session_id=session_id,
        user_prompt="write hello world",
        model_name="qwen3:4b",
        max_steps=5,
        policy_mode="auto_edit",
        cancel_evt=asyncio.Event(),
        provider_name="ollama",
    )

    with Session(engine) as db:
        run = db.get(Run, run_id)
        assert run.status == "failed"

        # Partial reasoning + content persisted as assistant message with failure metrics
        msgs = db.exec(select(Message).where(Message.session_id == session_id, Message.role == "assistant")).all()
        assert len(msgs) == 1
        assert msgs[0].thinking == "Let me design main.c first..."
        assert msgs[0].content == "Working on it..."
        saved_metrics = json.loads(msgs[0].metrics_json or "{}")
        assert saved_metrics["failure"]["failure_kind"] == "provider_timeout"
        assert saved_metrics["failure"]["run_id"] == run_id

        # Structured failure event payload
        events = db.exec(select(Event).where(Event.run_id == run_id, Event.event_type == "run.failed")).all()
        assert len(events) == 1
        payload = json.loads(events[0].payload_json)
        assert payload["failure_kind"] == "provider_timeout"
        assert payload["timeout_setting"] == "provider_timeout_seconds"
        assert payload["timeout_limit_ms"] > 0
        assert payload["provider"] == "ollama"
        assert payload["model"] == "qwen3:4b"
        assert payload["partial_thinking"] == "Let me design main.c first..."
        assert payload["partial_content"] == "Working on it..."
        assert payload["step"] == 1
        assert payload["first_token_wait_ms"] >= 0


@pytest.mark.asyncio
async def test_run_timeout_classifies_as_run_timeout(tmp_path: Path, monkeypatch):
    engine, session_id, run_id = _setup_run(tmp_path, monkeypatch)
    provider = _TimeoutProvider(TimeoutError("Run exceeded limit"))
    monkeypatch.setattr("chege_agent.providers.factory.get_provider", lambda name=None: provider)
    rm = RunManager(provider=provider, sandbox_factory=lambda root, slug: LocalSandbox(root))
    await rm._execute_loop(
        run_id=run_id,
        session_id=session_id,
        user_prompt="write hello world",
        model_name="gemini-2.0-flash",
        max_steps=5,
        policy_mode="auto_edit",
        cancel_evt=asyncio.Event(),
        provider_name="gemini",
    )

    with Session(engine) as db:
        events = db.exec(select(Event).where(Event.run_id == run_id, Event.event_type == "run.failed")).all()
        assert len(events) == 1
        payload = json.loads(events[0].payload_json)
        assert payload["failure_kind"] == "run_timeout"
        assert payload["timeout_setting"] == "run_timeout_seconds"
        assert payload["provider"] == "gemini"


def test_parse_text_tool_calls_standalone_json_fallback(tmp_path: Path):
    rm = RunManager(provider=None, sandbox_factory=lambda slug: LocalSandbox(tmp_path))

    # Fenced single JSON tool call for a registered tool is recovered
    fenced = '```json\n{"name": "write_file", "arguments": {"path": "main.c", "content": "int main(){}"}}\n```'
    parsed = rm._parse_text_tool_calls(fenced)
    assert len(parsed) == 1
    assert parsed[0]["function"]["name"] == "write_file"

    # Unregistered tool name is NOT executed
    unknown = '{"name": "nonexistent_tool", "arguments": {"x": 1}}'
    assert rm._parse_text_tool_calls(unknown) == []

    # Leading prose before a valid registered tool-call JSON is recovered (local model fallback)
    leading_prose = 'I will create the file now:\n{"name": "write_file", "arguments": {"path": "a.c", "content": ""}}'
    recovered = rm._parse_text_tool_calls(leading_prose)
    assert len(recovered) == 1
    assert recovered[0]["function"]["name"] == "write_file"

    # Normal prose containing non-tool JSON (extra keys or missing arguments) is NOT executed
    prose_non_tool = 'Here is an example:\n{"name": "write_file", "extra": 123, "arguments": {"path": "a.c"}}'
    assert rm._parse_text_tool_calls(prose_non_tool) == []


def test_context_builder_skips_empty_failure_only_assistant_messages(tmp_path: Path):
    from chege_agent.agent.context import ContextBuilder

    proj = Project(slug="proj", name="Proj")
    sess = DBSession(project_id=proj.id, title="Main")
    history = [
        Message(session_id=sess.id, role="user", content="Write hello world"),
        Message(
            session_id=sess.id,
            role="assistant",
            content="",
            thinking="partial thought...",
            thinking_ms=48400,
            metrics_json=json.dumps({"failure": {"failure_kind": "run_timeout"}}),
        ),
        Message(session_id=sess.id, role="user", content="Continue"),
    ]
    cb = ContextBuilder(tmp_path, proj, sess)
    assembled = cb.assemble_messages(history, cb.build_system_prompt())
    roles = [m.role for m in assembled]
    assert roles == ["system", "user", "user"]


@pytest.mark.asyncio
async def test_multi_step_thinking_ms_is_isolated_per_step(tmp_path: Path, monkeypatch):
    engine, session_id, run_id = _setup_run(tmp_path, monkeypatch)

    class _TwoStepProvider(Provider):
        def __init__(self):
            self.turn = 0

        async def list_models(self):
            return []

        async def stream_chat(self, model, messages, tools, options):
            self.turn += 1
            if self.turn == 1:
                yield ChatChunk(delta_thinking="Step 1 thinking...")
                await asyncio.sleep(0.06)
                yield ChatChunk(
                    delta_thinking=" done.",
                    tool_calls=[{"id": "tc_1", "function": {"name": "list_files", "arguments": {}}}],
                )
            else:
                # Step 2 emits NO thinking at all — must NOT inherit Step 1's thinking_ms
                await asyncio.sleep(0.05)
                yield ChatChunk(delta_content="Listed files successfully.")

    provider = _TwoStepProvider()
    monkeypatch.setattr("chege_agent.providers.factory.get_provider", lambda name=None: provider)
    rm = RunManager(provider=provider, sandbox_factory=lambda root, slug: LocalSandbox(root))
    await rm._execute_loop(
        run_id=run_id,
        session_id=session_id,
        user_prompt="list files",
        model_name="qwen3:4b",
        max_steps=5,
        policy_mode="auto_edit",
        cancel_evt=asyncio.Event(),
        provider_name="ollama",
    )

    with Session(engine) as db:
        msgs = db.exec(
            select(Message)
            .where(Message.session_id == session_id, Message.role == "assistant")
            .order_by(Message.created_at.asc())
        ).all()
        assert len(msgs) == 2
        assert (msgs[0].thinking_ms or 0) >= 40
        # Step 2 had no thinking -> thinking_ms must be None (not inflated by Step 1)
        assert msgs[1].thinking_ms is None
