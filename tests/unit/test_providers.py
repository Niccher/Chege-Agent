import pytest
from unittest.mock import AsyncMock, patch
from chege_agent.core.config import Settings
from chege_agent.providers.factory import get_provider
from chege_agent.providers.llama_cpp import LlamaCppProvider
from chege_agent.providers.ollama import OllamaProvider
from chege_agent.providers.openai_compat import OpenAICompatProvider


def test_provider_factory_default():
    settings = Settings(default_provider="llama_cpp")
    prov = get_provider(settings=settings)
    assert isinstance(prov, LlamaCppProvider)
    assert prov.base_url == settings.llamacpp_url


def test_provider_factory_explicit():
    settings = Settings()
    prov_llama = get_provider("llama_cpp", settings=settings)
    assert isinstance(prov_llama, LlamaCppProvider)

    prov_ollama = get_provider("ollama", settings=settings)
    assert isinstance(prov_ollama, OllamaProvider)

    prov_openai = get_provider("openai", settings=settings)
    assert isinstance(prov_openai, OpenAICompatProvider)


@pytest.mark.asyncio
async def test_llamacpp_provider_health_ok():
    prov = LlamaCppProvider(base_url="http://127.0.0.1:8080/v1")
    with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value.status_code = 200
        mock_get.return_value.headers = {"content-type": "application/json"}
        mock_get.return_value.json = lambda: {"status": "ok", "slots_idle": 1}
        health = await prov.check_health()
        assert health["status"] == "ok"


@pytest.mark.asyncio
async def test_llamacpp_provider_list_models_fallback():
    prov = LlamaCppProvider(base_url="http://127.0.0.1:8080/v1")
    with patch.object(prov, "check_health", new_callable=AsyncMock) as mock_health:
        mock_health.return_value = {"status": "ok"}
        with patch.object(OpenAICompatProvider, "list_models", new_callable=AsyncMock) as mock_super:
            mock_super.return_value = []
            models = await prov.list_models()
            assert len(models) == 1
            assert models[0].id == "default"
            assert models[0].provider == "llama_cpp"


@pytest.mark.asyncio
async def test_ollama_stream_chat_forwards_repeat_penalty_top_k_and_think():
    prov = OllamaProvider(base_url="http://127.0.0.1:11434")
    captured = []

    async def fake_stream():
        yield {"message": {"content": "ok"}, "done_reason": "stop"}

    async def fake_chat(**kwargs):
        captured.append(kwargs)
        return fake_stream()

    prov.client.chat = fake_chat
    from chege_agent.providers.base import InternalMessage, ModelOptions

    # 1. With repeat_penalty, top_k, and ollama_think set
    opts_set = ModelOptions(temperature=0.2, top_p=0.9, repeat_penalty=1.15, top_k=20, ollama_think=False)
    chunks = [c async for c in prov.stream_chat("qwen3:4b", [InternalMessage(role="user", content="hi")], [], opts_set)]
    assert chunks[0].delta_content == "ok"
    assert captured[-1]["options"]["repeat_penalty"] == 1.15
    assert captured[-1]["options"]["top_k"] == 20
    assert captured[-1]["think"] is False

    # 2. With all three None -> omitted from payload
    opts_none = ModelOptions(temperature=0.2, top_p=0.9, repeat_penalty=None, top_k=None, ollama_think=None)
    _ = [c async for c in prov.stream_chat("qwen3:4b", [InternalMessage(role="user", content="hi")], [], opts_none)]
    assert "repeat_penalty" not in captured[-1]["options"]
    assert "top_k" not in captured[-1]["options"]
    assert "think" not in captured[-1]


@pytest.mark.asyncio
async def test_openai_compat_stream_chat_never_sends_ollama_fields():
    from contextlib import asynccontextmanager
    from chege_agent.providers.base import InternalMessage, ModelOptions

    prov = OpenAICompatProvider(base_url="https://api.deepseek.com/v1", api_key="sk-test")
    seen_payloads = []

    class FakeResponse:
        status_code = 200

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}'
            yield "data: [DONE]"

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        @asynccontextmanager
        async def stream(self, method, url, headers=None, json=None):
            seen_payloads.append(json)
            yield FakeResponse()

    opts = ModelOptions(temperature=0.2, top_p=0.9, repeat_penalty=1.2, top_k=20, ollama_think=False)
    with patch("httpx.AsyncClient", return_value=FakeClient()):
        chunks = [c async for c in prov.stream_chat("deepseek-chat", [InternalMessage(role="user", content="hi")], [], opts)]
    assert chunks[0].delta_content == "hi"
    payload = seen_payloads[0]
    assert "repeat_penalty" not in payload
    assert "top_k" not in payload
    assert "think" not in payload
    assert "ollama_think" not in payload


def test_context_builder_conditional_text_protocol_instruction(tmp_path):
    from chege_agent.agent.context import ContextBuilder
    from chege_agent.db.models import Project, Session as DBSession

    proj = Project(name="Demo", slug="demo")
    sess = DBSession(project_id=proj.id)
    cb = ContextBuilder(tmp_path, proj, sess)

    native_prompt = cb.build_system_prompt(use_native_tools=True)
    assert "<tool_call>" not in native_prompt

    text_prompt = cb.build_system_prompt(use_native_tools=False)
    assert "<tool_call>" in text_prompt


def test_settings_api_validates_repeat_penalty_top_k_and_ollama_think(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from chege_agent.core.config import get_settings
    from chege_agent.main import create_app

    monkeypatch.setenv("CHEGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHEGE_WORKDIR", str(tmp_path / "workdir"))
    monkeypatch.setenv("CHEGE_LOGS_DIR", str(tmp_path / "logs"))
    get_settings.cache_clear()

    client = TestClient(create_app())

    # Valid update
    r = client.patch(
        "/api/v1/settings",
        json={"default_repeat_penalty": 1.15, "default_top_k": 20, "ollama_think": False},
    )
    assert r.status_code == 200
    body = r.json()["settings"]
    assert body["default_repeat_penalty"] == 1.15
    assert body["default_top_k"] == 20
    assert body["ollama_think"] is False

    # Clear nullable fields back to null
    r2 = client.put(
        "/api/v1/settings/defaults",
        json={"default_top_k": None, "ollama_think": None},
    )
    assert r2.status_code == 200
    body2 = r2.json()["settings"]
    assert body2["default_top_k"] is None
    assert body2["ollama_think"] is None

    # Toggle ollama_think true
    r3 = client.patch("/api/v1/settings", json={"ollama_think": True})
    assert r3.status_code == 200
    assert r3.json()["settings"]["ollama_think"] is True

    # Invalid bounds rejected
    r_bad_rp = client.patch("/api/v1/settings", json={"default_repeat_penalty": 3.5})
    assert r_bad_rp.status_code == 400
    r_bad_tk = client.patch("/api/v1/settings", json={"default_top_k": 0})
    assert r_bad_tk.status_code == 400


@pytest.mark.asyncio
async def test_openai_compat_sanitizes_orphaned_and_cross_provider_tool_calls():
    """DeepSeek/OpenAI reject histories with missing tool responses, interleaved
    system warnings, stray tool messages, or Ollama-style tool_calls lacking
    `id`/`type`/JSON-string `arguments`. Verify OpenAICompatProvider always
    emits a strictly valid OpenAI message sequence.
    """
    from contextlib import asynccontextmanager
    from chege_agent.providers.base import InternalMessage, ModelOptions

    prov = OpenAICompatProvider(base_url="https://api.deepseek.com/v1", api_key="sk-test")
    seen_payloads = []

    class FakeResponse:
        status_code = 200

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"done"},"finish_reason":"stop"}]}'
            yield "data: [DONE]"

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        @asynccontextmanager
        async def stream(self, method, url, headers=None, json=None):
            seen_payloads.append(json)
            yield FakeResponse()

    messages = [
        InternalMessage(role="system", content="You are Chege."),
        # Orphaned leading tool message (e.g. after budget truncation)
        InternalMessage(role="tool", tool_call_id="orphan_0", tool_name="read_file", content="stale"),
        InternalMessage(role="user", content="Read files and install compilers."),
        # Mixed/Ollama-style tool calls: missing `id`, missing `type`, dict `arguments`,
        # interleaved LoopGuard `system` warning, and one missing tool response (install_package).
        InternalMessage(
            role="assistant",
            content="Files already exist. Let me read them and install compilers.",
            tool_calls=[
                {"function": {"name": "read_file", "arguments": {"path": "main.c"}}},
                {"function": {"name": "read_file", "arguments": {"path": "main.cpp"}}},
                {"id": "call_install", "function": {"name": "install_package", "arguments": {"packages": ["gcc"]}}},
            ],
        ),
        InternalMessage(role="system", content="LoopGuard warning: repeated tool"),
        InternalMessage(role="tool", tool_call_id="read_file", tool_name="read_file", content="int main() {}"),
        InternalMessage(role="tool", tool_call_id="read_file", tool_name="read_file", content="int main() { return 0; }"),
        # User continues without install_package ever having returned a tool message
        InternalMessage(role="user", content="Continue from where the previous run was interrupted."),
        # Stray trailing tool message from an older buggy resume
        InternalMessage(role="tool", tool_call_id="call_install", tool_name="install_package", content="late"),
    ]

    opts = ModelOptions(temperature=0.2, top_p=0.9)
    with patch("httpx.AsyncClient", return_value=FakeClient()):
        chunks = [c async for c in prov.stream_chat("deepseek-chat", messages, [], opts)]
    assert chunks[0].delta_content == "done"

    sent = seen_payloads[0]["messages"]
    roles = [m["role"] for m in sent]
    # Expected strict order:
    # system -> user -> assistant(3 calls) -> tool -> tool -> tool(synthetic) -> system(deferred) -> user
    assert roles == ["system", "user", "assistant", "tool", "tool", "tool", "system", "user"]

    asst = sent[2]
    assert len(asst["tool_calls"]) == 3
    ids = [tc["id"] for tc in asst["tool_calls"]]
    assert len(set(ids)) == 3
    assert all(isinstance(tc["id"], str) and tc["id"] for tc in asst["tool_calls"])
    assert all(tc["type"] == "function" for tc in asst["tool_calls"])
    assert all(isinstance(tc["function"]["arguments"], str) for tc in asst["tool_calls"])

    # The 3 immediately following tool messages must match the 3 tool_call_ids 1-to-1
    assert [sent[3]["tool_call_id"], sent[4]["tool_call_id"], sent[5]["tool_call_id"]] == ids
    assert sent[3]["content"] == "int main() {}"
    assert sent[4]["content"] == "int main() { return 0; }"
    assert "interrupted" in sent[5]["content"].lower()
    assert sent[6]["role"] == "system"
    assert "LoopGuard" in sent[6]["content"]


def test_context_builder_repairs_unanswered_tool_calls(tmp_path):
    from chege_agent.agent.context import ContextBuilder
    from chege_agent.db.models import Message, Project, Session as DBSession

    proj = Project(name="Demo", slug="demo")
    sess = DBSession(project_id=proj.id)
    cb = ContextBuilder(tmp_path, proj, sess)

    history = [
        Message(session_id=sess.id, role="user", content="Compile it"),
        Message(
            session_id=sess.id,
            role="assistant",
            content="Reading files",
            tool_calls_json='[{"id":"c1","type":"function","function":{"name":"read_file","arguments":"{}"}},'
                            '{"id":"c2","type":"function","function":{"name":"install_package","arguments":"{}"}}]',
        ),
        Message(session_id=sess.id, role="tool", tool_call_id="c1", tool_name="read_file", content="ok"),
        Message(session_id=sess.id, role="user", content="Try again"),
    ]
    assembled = cb.assemble_messages(history, "sys")
    # system, user, assistant, tool(c1), tool(c2 synthetic), user
    assert [m.role for m in assembled] == ["system", "user", "assistant", "tool", "tool", "user"]
    assert assembled[3].tool_call_id == "c1"
    assert assembled[4].tool_call_id == "c2"

