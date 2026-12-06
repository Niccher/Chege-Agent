"""Multi-format attachment validation and text extraction helpers.

Supports raster images (PNG, JPEG, WEBP, GIF) and documents (PDF, DOCX,
plain text, Markdown, CSV, JSON, YAML, XML, logs, and common source code files).
"""
from __future__ import annotations

import io
from pathlib import Path
import xml.etree.ElementTree as ET
import zipfile

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB

ALLOWED_IMAGE_MIMES: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

ALLOWED_IMAGE_EXTS: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

# Allowed document / text / code extensions -> canonical MIME type
ALLOWED_DOC_EXTS: dict[str, str] = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".xml": "application/xml",
    ".toml": "application/toml",
    ".ini": "text/plain",
    ".cfg": "text/plain",
    ".env": "text/plain",
    ".log": "text/plain",
    ".sql": "application/sql",
    ".py": "text/x-python",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".cjs": "text/javascript",
    ".ts": "text/typescript",
    ".tsx": "text/typescript",
    ".jsx": "text/javascript",
    ".html": "text/html",
    ".htm": "text/html",
    ".css": "text/css",
    ".scss": "text/css",
    ".c": "text/x-c",
    ".h": "text/x-c",
    ".cpp": "text/x-c++",
    ".hpp": "text/x-c++",
    ".cc": "text/x-c++",
    ".java": "text/x-java-source",
    ".kt": "text/x-kotlin",
    ".go": "text/x-go",
    ".rs": "text/x-rust",
    ".rb": "text/x-ruby",
    ".php": "text/x-php",
    ".sh": "text/x-shellscript",
    ".bash": "text/x-shellscript",
    ".zsh": "text/x-shellscript",
    ".ps1": "text/plain",
    ".r": "text/plain",
    ".swift": "text/x-swift",
    ".dart": "text/x-dart",
}

DOC_MIME_TO_EXT: dict[str, str] = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/csv": ".csv",
    "application/json": ".json",
    "application/yaml": ".yaml",
    "text/yaml": ".yaml",
    "application/xml": ".xml",
    "text/xml": ".xml",
    "text/html": ".html",
    "text/css": ".css",
    "text/javascript": ".js",
    "application/javascript": ".js",
}


def is_valid_image_bytes(data: bytes) -> bool:
    return (
        data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith(b"\xff\xd8\xff")
        or (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
        or data.startswith((b"GIF87a", b"GIF89a"))
    )


def validate_upload(filename: str, mime_type: str, data: bytes) -> tuple[str, str, str]:
    """Validate uploaded bytes and return `(kind, ext, canonical_mime)`.

    `kind` is `"image"` or `"document"`. Raises `ValueError` on unsupported or
    malformed payloads.
    """
    if not data:
        raise ValueError("Uploaded file payload is empty")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("File exceeds the 10 MB upload limit")

    mime = (mime_type or "").split(";")[0].strip().lower()
    orig_ext = Path(filename or "").suffix.lower()

    # 1. Raster images (including generic application/octet-stream from OS drag-and-drop)
    if mime in ALLOWED_IMAGE_MIMES or (mime in ("", "application/octet-stream") and orig_ext in ALLOWED_IMAGE_EXTS):
        if not is_valid_image_bytes(data):
            raise ValueError("Uploaded bytes are not a valid PNG, JPEG, WEBP, or GIF image")
        if mime in ALLOWED_IMAGE_MIMES:
            return "image", ALLOWED_IMAGE_MIMES[mime], mime
        canonical_mime = ALLOWED_IMAGE_EXTS[orig_ext]
        return "image", ALLOWED_IMAGE_MIMES[canonical_mime], canonical_mime

    # 2. Documents (PDF, DOCX, text/code)
    ext = orig_ext if orig_ext in ALLOWED_DOC_EXTS else DOC_MIME_TO_EXT.get(mime, "")
    if not ext or ext not in ALLOWED_DOC_EXTS:
        raise ValueError(
            f"Unsupported file type '{orig_ext or mime or 'unknown'}'. "
            "Allowed: PNG, JPEG, WEBP, GIF, PDF, DOCX, TXT, MD, CSV, JSON, YAML, XML, and source code files."
        )

    canonical_mime = ALLOWED_DOC_EXTS[ext]

    if ext == ".pdf":
        if not data.startswith(b"%PDF-"):
            raise ValueError("Uploaded file does not have a valid PDF header")
        return "document", ext, canonical_mime

    if ext == ".docx":
        if not data.startswith(b"PK\x03\x04"):
            raise ValueError("Uploaded file is not a valid DOCX archive")
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                if "word/document.xml" not in zf.namelist():
                    raise ValueError("Uploaded DOCX is missing word/document.xml")
        except zipfile.BadZipFile:
            raise ValueError("Uploaded file is not a valid DOCX archive")
        return "document", ext, canonical_mime

    # Plain text / code files: reject binary NUL bytes and invalid UTF-8
    if b"\x00" in data[:8192]:
        raise ValueError("Uploaded text file contains binary NUL bytes")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            data.decode("latin-1")
        except Exception:
            raise ValueError("Uploaded text file could not be decoded as text")

    return "document", ext, canonical_mime


def _extract_docx_text(path: Path) -> str:
    """Extract paragraph text from a .docx file using Python stdlib only."""
    with zipfile.ZipFile(path) as zf:
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    ns_w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    paragraphs: list[str] = []
    for para in root.iter(f"{ns_w}p"):
        texts = [node.text for node in para.iter(f"{ns_w}t") if node.text]
        line = "".join(texts).strip()
        if line:
            paragraphs.append(line)
    return "\n".join(paragraphs)


def _extract_pdf_text(path: Path) -> str:
    """Extract page text from a .pdf file using pypdf if available."""
    try:
        from pypdf import PdfReader
    except ImportError:
        return "[PDF text extraction unavailable: install pypdf to extract text automatically.]"

    reader = PdfReader(str(path))
    pages: list[str] = []
    for idx, page in enumerate(reader.pages, start=1):
        try:
            txt = (page.extract_text() or "").strip()
        except Exception:
            txt = ""
        if txt:
            pages.append(f"--- Page {idx} ---\n{txt}")
    return "\n\n".join(pages) or "[PDF contains no extractable text (possibly scanned images).]"


def extract_document_text(path: Path, max_chars: int = 12000) -> tuple[str, bool]:
    """Return `(text, truncated)` for a workspace document file."""
    ext = path.suffix.lower()
    try:
        if ext == ".docx":
            text = _extract_docx_text(path)
        elif ext == ".pdf":
            text = _extract_pdf_text(path)
        else:
            raw = path.read_bytes()
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("latin-1", errors="replace")
    except Exception as exc:
        return f"[Could not extract text from {path.name}: {exc}]", False

    if len(text) > max_chars:
        return text[:max_chars], True
    return text, False
