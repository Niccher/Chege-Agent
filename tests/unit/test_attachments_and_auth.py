import base64
import io
import json
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from chege_agent.agent.context import ContextBuilder
from chege_agent.core.config import get_settings
from chege_agent.core.documents import extract_document_text, validate_upload
from chege_agent.db.models import Message, Project, Session as DBSession
from chege_agent.main import create_app
from chege_agent.providers.base import InternalMessage, ModelOptions
from chege_agent.providers.openai_compat import OpenAICompatProvider


def _make_minimal_docx(paragraphs: list[str]) -> bytes:
    buf = io.BytesIO()
    body = "".join(
        f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", xml)
    return buf.getvalue()


def test_validate_and_extract_documents(tmp_path: Path):
    # Plain text
    kind, ext, mime = validate_upload("notes.txt", "text/plain", b"Hello Chege\nLine 2")
    assert (kind, ext, mime) == ("document", ".txt", "text/plain")

    # DOCX (stdlib zipfile)
    docx_bytes = _make_minimal_docx(["Quarterly Summary", "Revenue grew 20%."])
    kind, ext, mime = validate_upload("report.docx", "", docx_bytes)
    assert kind == "document" and ext == ".docx"
    docx_path = tmp_path / "report.docx"
    docx_path.write_bytes(docx_bytes)
    text, truncated = extract_document_text(docx_path)
    assert not truncated
    assert "Quarterly Summary" in text
    assert "Revenue grew 20%." in text

    # PDF magic validation
    with pytest.raises(ValueError, match="valid PDF"):
        validate_upload("fake.pdf", "application/pdf", b"not a pdf")
    kind, ext, mime = validate_upload("spec.pdf", "application/pdf", b"%PDF-1.4\n%%EOF")
    assert (kind, ext, mime) == ("document", ".pdf", "application/pdf")

    # Reject binary NUL bytes in .txt
    with pytest.raises(ValueError, match="NUL bytes"):
        validate_upload("bad.txt", "text/plain", b"abc\x00def")


def test_upload_and_preview_endpoints_for_documents(tmp_path: Path, monkeypatch):
    import chege_agent.db.database as db_mod

    monkeypatch.setenv("CHEGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHEGE_WORKDIR", str(tmp_path / "workdir"))
    monkeypatch.setenv("CHEGE_LOGS_DIR", str(tmp_path / "logs"))
    get_settings.cache_clear()
    db_mod._engine = None

    with TestClient(create_app()) as client:
        r_proj = client.post("/api/v1/projects", json={"name": "Docs Demo"})
        assert r_proj.status_code == 201
        proj_body = r_proj.json()
        slug = (proj_body.get("project") or proj_body)["slug"]

        docx_bytes = _make_minimal_docx(["Architecture Spec", "Use FastAPI + SQLite."])
        r_up = client.post(
            "/api/v1/files/upload",
            json={
                "project_slug": slug,
                "filename": "spec.docx",
                "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "data_base64": base64.b64encode(docx_bytes).decode("ascii"),
            },
        )
        assert r_up.status_code == 200
        att = r_up.json()["attachment"]
        assert att["kind"] == "document"
        assert att["name"] == "spec.docx"
        assert att["path"].startswith(".chege/uploads/")

        r_prev = client.get("/api/v1/files/preview", params={"project_slug": slug, "path": att["path"]})
        assert r_prev.status_code == 200
        body = r_prev.json()
        assert body["kind"] == "document"
        assert "Architecture Spec" in body["content"]
        assert "Use FastAPI + SQLite." in body["content"]
    db_mod._engine = None


def test_context_builder_inlines_document_text_and_never_sends_docs_as_images(tmp_path: Path):
    uploads = tmp_path / ".chege" / "uploads"
    uploads.mkdir(parents=True)
    doc_path = uploads / "notes.txt"
    doc_path.write_text("Important project constraint: use C11.", encoding="utf-8")

    proj = Project(name="Demo", slug="demo")
    sess = DBSession(project_id=proj.id)
    cb = ContextBuilder(tmp_path, proj, sess)

    history = [
        Message(
            session_id=sess.id,
            role="user",
            content="Please follow the attached notes.",
            media_json=json.dumps([
                {
                    "path": ".chege/uploads/notes.txt",
                    "name": "notes.txt",
                    "mime_type": "text/plain",
                    "kind": "document",
                    "size_bytes": 38,
                }
            ]),
        )
    ]
    assembled = cb.assemble_messages(history, "sys")
    user_msg = assembled[-1]
    assert user_msg.images is None
    assert "Important project constraint: use C11." in user_msg.content
    assert "[Attached document saved in workspace: .chege/uploads/notes.txt]" in user_msg.content


@pytest.mark.asyncio
async def test_openai_compat_fails_fast_when_cloud_api_key_missing():
    prov = OpenAICompatProvider(
        base_url="https://api.deepseek.com/v1",
        api_key=None,
        provider_id="deepseek",
    )
    opts = ModelOptions()
    with pytest.raises(RuntimeError, match="no API key is configured"):
        _ = [c async for c in prov.stream_chat("deepseek-chat", [InternalMessage(role="user", content="hi")], [], opts)]


@pytest.mark.asyncio
async def test_openai_compat_enriches_401_error():
    prov = OpenAICompatProvider(
        base_url="https://api.deepseek.com/v1",
        api_key="sk-bad-key",
        provider_id="deepseek",
    )

    class Fake401Response:
        status_code = 401

        async def aread(self):
            return b'{"error":{"message":"Authentication Fails (governor)"}}'

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        @asynccontextmanager
        async def stream(self, method, url, headers=None, json=None):
            yield Fake401Response()

    opts = ModelOptions()
    with patch("httpx.AsyncClient", return_value=FakeClient()):
        with pytest.raises(RuntimeError, match="Authentication failed \\(401\\) for 'deepseek'"):
            _ = [c async for c in prov.stream_chat("deepseek-chat", [InternalMessage(role="user", content="hi")], [], opts)]


def test_validate_png_with_octet_stream_mime():
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    kind, ext, mime = validate_upload("screenshot.png", "application/octet-stream", png_bytes)
    assert (kind, ext, mime) == ("image", ".png", "image/png")


def test_context_builder_never_drops_current_user_turn_with_multiple_large_docs(tmp_path: Path):
    uploads = tmp_path / ".chege" / "uploads"
    uploads.mkdir(parents=True)
    atts = []
    for i in range(3):
        p = uploads / f"doc{i}.txt"
        p.write_text(f"Doc {i} content: " + ("word " * 2000), encoding="utf-8")
        atts.append({
            "path": f".chege/uploads/doc{i}.txt",
            "name": f"doc{i}.txt",
            "mime_type": "text/plain",
            "kind": "document",
            "size_bytes": p.stat().st_size,
        })
    proj = Project(name="Sim", slug="sim")
    sess = DBSession(project_id=proj.id)
    cb = ContextBuilder(tmp_path, proj, sess, max_budget=8192)
    history = [
        Message(session_id=sess.id, role="user", content="Previous turn"),
        Message(session_id=sess.id, role="assistant", content="Previous reply"),
        Message(session_id=sess.id, role="user", content="Summarize these 3 docs", media_json=json.dumps(atts)),
    ]
    msgs = cb.assemble_messages(history, "system prompt", reserve_for_completion=1024, tool_tokens=2000)
    roles = [m.role for m in msgs]
    assert roles[-1] == "user"
    assert "Summarize these 3 docs" in msgs[-1].content
    assert "doc0.txt" in msgs[-1].content
    assert "doc2.txt" in msgs[-1].content


def test_openai_compat_does_not_flag_local_docker_or_http_endpoints_as_cloud():
    for base_url, pid in [
        ("http://127.0.0.1:8080/v1", "llama_cpp"),
        ("http://host.docker.internal:8080/v1", "llama_cpp"),
        ("http://llamacpp:8080/v1", "llama_cpp"),
        ("http://vllm:8000/v1", "custom"),
        ("https://192.168.1.50:8443/v1", "custom"),
    ]:
        prov = OpenAICompatProvider(base_url=base_url, api_key=None, provider_id=pid)
        assert not prov._is_remote_cloud_endpoint(), f"Unexpectedly treated {base_url} as cloud"

    cloud_prov = OpenAICompatProvider(base_url="https://api.deepseek.com/v1", api_key=None, provider_id="deepseek")
    assert cloud_prov._is_remote_cloud_endpoint()
