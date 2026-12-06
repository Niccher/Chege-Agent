from pathlib import Path
import pytest
from fastapi import HTTPException
from sqlmodel import SQLModel, Session, create_engine

from chege_agent.api.v1.files_router import get_file_content
from chege_agent.core.config import Settings
from chege_agent.db.models import Project


def _setup_project(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    SQLModel.metadata.create_all(engine)
    workdir = tmp_path / "workdir"
    project_dir = workdir / "demo-proj"
    project_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(data_dir=tmp_path / "data", workdir=workdir, logs_dir=tmp_path / "logs")
    with Session(engine) as db:
        db.add(Project(slug="demo-proj", name="Demo Proj"))
        db.commit()
    return engine, settings, project_dir


def test_file_content_returns_rich_text_metadata(tmp_path: Path):
    engine, settings, project_dir = _setup_project(tmp_path)
    (project_dir / "src").mkdir()
    src_file = project_dir / "src" / "main.cpp"
    src_file.write_text('#include <iostream>\nint main() {\n  std::cout << "hi\\n";\n  return 0;\n}\n', encoding="utf-8")
    dockerfile = project_dir / "Dockerfile"
    dockerfile.write_text("FROM python:3.12-slim\n", encoding="utf-8")

    with Session(engine) as db:
        res = get_file_content("demo-proj", "src/main.cpp", settings=settings, db=db)
        assert res["kind"] == "text"
        assert res["language"] == "cpp"
        assert res["line_count"] == 5
        assert res["size_bytes"] == src_file.stat().st_size
        assert res["truncated"] is False
        assert res["modified_at"]
        assert "std::cout" in res["content"]

        df_res = get_file_content("demo-proj", "Dockerfile", settings=settings, db=db)
        assert df_res["kind"] == "text"
        assert df_res["language"] == "dockerfile"
        assert df_res["line_count"] == 1


def test_file_content_returns_binary_metadata_without_error(tmp_path: Path):
    engine, settings, project_dir = _setup_project(tmp_path)
    bin_file = project_dir / "sample.bin"
    bin_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")

    with Session(engine) as db:
        res = get_file_content("demo-proj", "sample.bin", settings=settings, db=db)
        assert res["kind"] == "binary"
        assert res["content"] is None
        assert res["line_count"] is None
        assert res["size_bytes"] == bin_file.stat().st_size
        assert res["language"] == "binary"
        assert res["mime_type"] == "application/octet-stream"


def test_file_content_blocks_path_traversal(tmp_path: Path):
    engine, settings, _ = _setup_project(tmp_path)
    with Session(engine) as db:
        with pytest.raises(HTTPException) as exc:
            get_file_content("demo-proj", "../escape.txt", settings=settings, db=db)
        assert exc.value.status_code == 403
