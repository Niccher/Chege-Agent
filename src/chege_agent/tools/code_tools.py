"""AST and polyglot symbol navigation tools for Chege Agent.

Provides lightweight, zero-dependency symbol outlines and workspace-wide symbol
definition lookup so models can navigate codebases without reading entire files.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
from typing import NamedTuple

import pathspec
from pydantic import BaseModel, Field

from chege_agent.security.paths import resolve_in
from chege_agent.tools.base import BaseTool, RiskLevel, ToolContext, ToolResult

MAX_CODE_FILE_BYTES = 5 * 1024 * 1024  # 5 MB safety cap


class SymbolInfo(NamedTuple):
    kind: str
    name: str
    signature: str
    start_line: int
    end_line: int


_POLYGLOT_PATTERNS: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    "js": [
        ("class", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)")),
        ("interface", re.compile(r"^\s*(?:export\s+)?interface\s+([A-Za-z_$][\w$]*)")),
        ("type", re.compile(r"^\s*(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*=")),
        ("function", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s+([A-Za-z_$][\w$]*)")),
        ("const_fn", re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>")),
    ],
    "go": [
        ("type", re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b")),
        ("func", re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\(")),
    ],
    "rust": [
        ("struct", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)")),
        ("impl", re.compile(r"^\s*impl(?:<[^>]*>)?\s+([A-Za-z_][\w:<>]*)")),
        ("fn", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)")),
    ],
    "jvm": [
        ("class", re.compile(r"^\s*(?:public|private|protected|internal|abstract|final|data|sealed|open|\s)*(?:class|interface|enum|object|record)\s+([A-Za-z_]\w*)")),
        ("func", re.compile(r"^\s*(?:public|private|protected|internal|override|suspend|static|\s)*fun\s+(?:<[^>]+>\s+)?([A-Za-z_]\w*)\s*\(")),
    ],
    "c": [
        ("struct", re.compile(r"^\s*(?:typedef\s+)?(?:struct|class|enum)\s+([A-Za-z_]\w*)")),
        ("func", re.compile(r"^[A-Za-z_][\w\s\*&:<>]*\s+([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:const\s*)?\{")),
    ],
}

_EXT_LANG = {
    ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js",
    ".ts": "js", ".tsx": "js", ".mts": "js",
    ".go": "go",
    ".rs": "rust",
    ".java": "jvm", ".kt": "jvm", ".kts": "jvm",
    ".c": "c", ".h": "c", ".cpp": "c", ".hpp": "c", ".cc": "c",
}


def _extract_python_symbols(source: str) -> list[SymbolInfo]:
    tree = ast.parse(source)
    symbols: list[SymbolInfo] = []

    def _fmt_args(args: ast.arguments) -> str:
        names = [a.arg for a in args.posonlyargs + args.args]
        if args.vararg:
            names.append(f"*{args.vararg.arg}")
        names.extend(a.arg for a in args.kwonlyargs)
        if args.kwarg:
            names.append(f"**{args.kwarg.arg}")
        return ", ".join(names)

    def _visit(node: ast.AST, prefix: str = "") -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                qual = f"{prefix}{child.name}"
                symbols.append(
                    SymbolInfo(
                        kind="class",
                        name=qual,
                        signature=f"class {child.name}",
                        start_line=child.lineno,
                        end_line=getattr(child, "end_lineno", child.lineno) or child.lineno,
                    )
                )
                _visit(child, prefix=f"{qual}.")
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{prefix}{child.name}"
                kind = "method" if prefix else "function"
                async_kw = "async " if isinstance(child, ast.AsyncFunctionDef) else ""
                sig = f"{async_kw}def {child.name}({_fmt_args(child.args)})"
                symbols.append(
                    SymbolInfo(
                        kind=kind,
                        name=qual,
                        signature=sig,
                        start_line=child.lineno,
                        end_line=getattr(child, "end_lineno", child.lineno) or child.lineno,
                    )
                )

    _visit(tree)
    return symbols


def _extract_polyglot_symbols(source: str, lang: str) -> list[SymbolInfo]:
    patterns = _POLYGLOT_PATTERNS.get(lang, [])
    symbols: list[SymbolInfo] = []
    for idx, line in enumerate(source.splitlines(), start=1):
        for kind, pat in patterns:
            m = pat.match(line)
            if m:
                name = m.group(1)
                sig = line.strip()[:120]
                symbols.append(SymbolInfo(kind=kind, name=name, signature=sig, start_line=idx, end_line=idx))
                break
    return symbols


def extract_file_symbols(path: Path) -> list[SymbolInfo]:
    """Extract symbols from a supported source file (Python AST or polyglot regex)."""
    suffix = path.suffix.lower()
    if suffix != ".py" and suffix not in _EXT_LANG:
        return []
    if path.stat().st_size > MAX_CODE_FILE_BYTES:
        return []
    with path.open("rb") as bf:
        if b"\x00" in bf.read(1024):
            return []
    source = path.read_text(encoding="utf-8", errors="replace")
    if suffix == ".py":
        try:
            return _extract_python_symbols(source)
        except SyntaxError:
            return []
    return _extract_polyglot_symbols(source, _EXT_LANG[suffix])


def _load_gitignore(root: Path) -> pathspec.PathSpec:
    patterns = [".git/", "node_modules/", "__pycache__/", ".venv/", "venv/", "py-env/", "target/", "dist/", "build/"]
    gi = root / ".gitignore"
    if gi.exists():
        try:
            patterns.extend(gi.read_text(encoding="utf-8").splitlines())
        except OSError:
            pass
    return pathspec.PathSpec.from_lines("gitignore", patterns)


# ---------------------------------------------------------------------------
# file_outline
# ---------------------------------------------------------------------------

class FileOutlineInput(BaseModel):
    path: str = Field(description="Relative path to a source code file inside the workspace.")


class FileOutlineTool(BaseTool):
    name = "file_outline"
    description = "List classes, functions, methods, and line ranges in a source file without reading the full body."
    risk = RiskLevel.READ
    args_model = FileOutlineInput

    async def run(self, ctx: ToolContext, args: FileOutlineInput) -> ToolResult:
        try:
            full_path = resolve_in(ctx.workspace_root, args.path)
        except Exception as e:
            return ToolResult(content=f"ERROR: {e}", is_error=True)

        if not full_path.exists() or not full_path.is_file():
            return ToolResult(content=f"ERROR: File '{args.path}' not found.", is_error=True)

        if full_path.stat().st_size > MAX_CODE_FILE_BYTES:
            return ToolResult(content=f"ERROR: File '{args.path}' exceeds the 5MB limit.", is_error=True)

        with full_path.open("rb") as bf:
            if b"\x00" in bf.read(1024):
                return ToolResult(content=f"ERROR: Cannot outline binary file '{args.path}'.", is_error=True)

        if full_path.suffix.lower() == ".py":
            source = full_path.read_text(encoding="utf-8", errors="replace")
            try:
                symbols = _extract_python_symbols(source)
            except SyntaxError as exc:
                line_hint = f" at line {exc.lineno}" if exc.lineno else ""
                return ToolResult(
                    content=f"ERROR: Python syntax error in '{args.path}'{line_hint}: {exc.msg}",
                    is_error=True,
                )
        else:
            symbols = extract_file_symbols(full_path)
        if not symbols:
            return ToolResult(content=f"No top-level symbols found in '{args.path}'.")

        lines = [f"Outline for {args.path} ({len(symbols)} symbols):"]
        for s in symbols:
            span = f"L{s.start_line}-L{s.end_line}" if s.end_line != s.start_line else f"L{s.start_line}"
            lines.append(f"  {span:12s} [{s.kind:9s}] {s.signature}")
        return ToolResult(content="\n".join(lines))


# ---------------------------------------------------------------------------
# find_symbol
# ---------------------------------------------------------------------------

class FindSymbolInput(BaseModel):
    name: str = Field(description="Symbol name (or substring) to search for across workspace definitions.")
    path: str = Field(default=".", description="Relative directory or file to search within.")
    exact: bool = Field(default=False, description="Require an exact symbol name match instead of substring match.")


class FindSymbolTool(BaseTool):
    name = "find_symbol"
    description = "Find class, function, method, or type definitions across the workspace with file paths and line ranges."
    risk = RiskLevel.READ
    args_model = FindSymbolInput

    async def run(self, ctx: ToolContext, args: FindSymbolInput) -> ToolResult:
        query = (args.name or "").strip()
        if not query:
            return ToolResult(content="ERROR: Symbol name cannot be empty.", is_error=True)
        try:
            target = resolve_in(ctx.workspace_root, args.path)
        except Exception as e:
            return ToolResult(content=f"ERROR: {e}", is_error=True)
        if not target.exists():
            return ToolResult(content=f"ERROR: Path '{args.path}' not found.", is_error=True)

        root_resolved = ctx.workspace_root.resolve()
        spec = _load_gitignore(root_resolved)
        q_lower = query.lower()
        matches: list[str] = []
        max_matches = 100

        def _scan_file(fp: Path) -> None:
            for sym in extract_file_symbols(fp):
                short_name = sym.name.rsplit(".", 1)[-1]
                hit = (
                    (short_name == query or sym.name == query)
                    if args.exact
                    else (q_lower in sym.name.lower())
                )
                if hit:
                    rel = fp.resolve().relative_to(root_resolved).as_posix()
                    span = f"L{sym.start_line}-L{sym.end_line}" if sym.end_line != sym.start_line else f"L{sym.start_line}"
                    matches.append(f"{rel}:{span} [{sym.kind}] {sym.signature}")
                    if len(matches) >= max_matches:
                        return

        if target.is_file():
            _scan_file(target)
        else:
            for current_root, dirnames, filenames in os.walk(target.resolve()):
                current_path = Path(current_root)
                kept: list[str] = []
                for d in dirnames:
                    rel_d = (current_path / d).relative_to(root_resolved).as_posix() + "/"
                    if not spec.match_file(rel_d):
                        kept.append(d)
                dirnames[:] = kept

                for f in filenames:
                    fp = current_path / f
                    if fp.suffix.lower() != ".py" and fp.suffix.lower() not in _EXT_LANG:
                        continue
                    rel_f = fp.relative_to(root_resolved).as_posix()
                    if spec.match_file(rel_f):
                        continue
                    _scan_file(fp)
                    if len(matches) >= max_matches:
                        break
                if len(matches) >= max_matches:
                    break

        if not matches:
            return ToolResult(content=f"No symbol definitions found matching '{query}'.")

        truncated = len(matches) >= max_matches
        header = f"Symbol definitions matching '{query}' ({len(matches)}{'+' if truncated else ''}):\n"
        return ToolResult(content=header + "\n".join(matches), truncated=truncated)
