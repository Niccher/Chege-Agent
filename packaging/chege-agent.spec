# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for building standalone Chege Agent binaries.

Build locally:
    pip install pyinstaller
    pyinstaller --clean --noconfirm packaging/chege-agent.spec
"""
from pathlib import Path
from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve().parent

hiddenimports = (
    collect_submodules("chege_agent")
    + collect_submodules("uvicorn")
    + collect_submodules("starlette")
    + collect_submodules("fastapi")
    + collect_submodules("sqlmodel")
    + collect_submodules("sqlalchemy.dialects.sqlite")
    + collect_submodules("pydantic")
    + collect_submodules("pydantic_settings")
    + [
        "httpx",
        "ollama",
        "docker",
        "structlog",
        "pathspec",
        "aiofiles",
        "multipart",
    ]
)

datas = [
    (str(ROOT / "src" / "chege_agent" / "webui"), "webui"),
]

a = Analysis(
    [str(ROOT / "src" / "chege_agent" / "cli.py")],
    pathex=[str(ROOT / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "mypy", "ruff"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="chege-agent",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
)
