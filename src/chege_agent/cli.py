"""Command-line entrypoint for Chege Agent (native binary and pip installs).

Usage:
    chege-agent --version
    chege-agent serve [--host 127.0.0.1] [--port 8000] [--sandbox auto|docker|local] [--open]
    chege-agent logs [--app | --llama | --modelctl | --all] [-n 50] [-f]
"""
from __future__ import annotations

import argparse
from collections import deque
import os
from pathlib import Path
import sys
import threading
import time
import urllib.request
import webbrowser

from chege_agent.version import __version__


def _detect_docker_sandbox(image: str) -> bool:
    """Return True if a local Docker daemon is reachable and has the sandbox image."""
    try:
        import docker

        client = docker.from_env(timeout=3)
        client.ping()
        client.images.get(image)
        return True
    except Exception:
        return False


def _open_browser_when_ready(url: str, timeout: float = 20.0) -> None:
    """Wait until /healthz responds 200, then open the user's browser."""
    health_url = url.rstrip("/") + "/healthz"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=1.5) as resp:
                if resp.status == 200:
                    webbrowser.open(url)
                    return
        except Exception:
            time.sleep(0.3)


def _apply_native_defaults(args: argparse.Namespace) -> None:
    """Configure environment variables for running natively outside Docker."""
    os.environ["CHEGE_HOST"] = args.host
    os.environ["CHEGE_PORT"] = str(args.port)

    # Native runs talk to localhost directly instead of host.docker.internal.
    if not Path("/.dockerenv").exists():
        os.environ.setdefault("CHEGE_LLAMACPP_URL", "http://127.0.0.1:8080/v1")
        os.environ.setdefault("CHEGE_LLAMACPP_CONTROL_URL", "http://127.0.0.1:8081")
        os.environ.setdefault("CHEGE_OLLAMA_URL", "http://127.0.0.1:11434")

    sandbox_choice = args.sandbox
    sandbox_image = os.environ.get("CHEGE_DEFAULT_SANDBOX_IMAGE", "chege-agent-sandbox-polyglot:latest")
    if sandbox_choice == "auto":
        if _detect_docker_sandbox(sandbox_image):
            os.environ["CHEGE_SANDBOX_BACKEND"] = "docker"
            os.environ.setdefault("CHEGE_DOCKER_SOCKET_PROXY", "env")
            print(f"[chege-agent] Sandbox: docker (local daemon, image {sandbox_image})")
        else:
            os.environ["CHEGE_SANDBOX_BACKEND"] = "local"
            print("[chege-agent] Sandbox: local (Docker daemon or sandbox image not found; using sanitized local execution)")
    elif sandbox_choice == "docker":
        os.environ["CHEGE_SANDBOX_BACKEND"] = "docker"
        if not Path("/.dockerenv").exists():
            os.environ.setdefault("CHEGE_DOCKER_SOCKET_PROXY", "env")
        print(f"[chege-agent] Sandbox: docker ({os.environ.get('CHEGE_DOCKER_SOCKET_PROXY', 'env')})")
    else:
        os.environ["CHEGE_SANDBOX_BACKEND"] = "local"
        print("[chege-agent] Sandbox: local (explicit)")


def cmd_serve(args: argparse.Namespace) -> int:
    """Start the FastAPI/Uvicorn web server."""
    _apply_native_defaults(args)

    # Reset cached settings so CLI overrides take effect cleanly.
    from chege_agent.core.config import get_settings

    get_settings.cache_clear()
    settings = get_settings()

    # Ensure rotating file log exists for `chege-agent logs`.
    import logging
    from logging.handlers import RotatingFileHandler

    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = settings.logs_dir / "chege-agent.log"
    file_handler = RotatingFileHandler(log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logging.getLogger().addHandler(file_handler)

    display_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    url = f"http://{display_host}:{args.port}/"
    print(f"[chege-agent] Chege Agent v{__version__} starting at {url}")
    print(f"[chege-agent] Logs: {log_path}")

    if args.open:
        threading.Thread(target=_open_browser_when_ready, args=(url,), daemon=True).start()

    import uvicorn
    from chege_agent.main import app as fastapi_app

    if args.reload and not getattr(sys, "frozen", False):
        uvicorn.run(
            "chege_agent.main:app",
            host=args.host,
            port=args.port,
            log_level=args.log_level.lower(),
            reload=True,
        )
    else:
        uvicorn.run(
            fastapi_app,
            host=args.host,
            port=args.port,
            log_level=args.log_level.lower(),
        )
    return 0


def _resolve_log_targets(args: argparse.Namespace) -> list[tuple[str, Path]]:
    """Map CLI log flags to concrete log file paths."""
    logs_dir = Path(os.environ.get("CHEGE_LOGS_DIR", "./var/logs"))
    llama_home = Path(os.environ.get("CHEGE_LLAMACPP_HOME", "./.llamacpp")).expanduser()

    catalog = {
        "app": logs_dir / "chege-agent.log",
        "llama": llama_home / "llama-server.log",
        "modelctl": llama_home / "modelctl.log",
    }

    if args.all:
        return list(catalog.items())

    selected: list[tuple[str, Path]] = []
    if args.llama:
        selected.append(("llama", catalog["llama"]))
    if args.modelctl:
        selected.append(("modelctl", catalog["modelctl"]))
    if args.app or not selected:
        selected.append(("app", catalog["app"]))
    return selected


def cmd_logs(args: argparse.Namespace) -> int:
    """Display and optionally follow Chege Agent, llama.cpp, or modelctl logs."""
    targets = _resolve_log_targets(args)
    multi = len(targets) > 1
    positions: dict[str, int] = {}

    for label, path in targets:
        if not path.exists():
            print(f"[{label}] No log file yet at {path}")
            positions[label] = 0
            continue
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            tail = deque(fh, maxlen=max(1, args.lines))
            positions[label] = fh.tell()
        for line in tail:
            prefix = f"[{label}] " if multi else ""
            sys.stdout.write(prefix + line)
    sys.stdout.flush()

    if not args.follow:
        return 0

    try:
        while True:
            any_output = False
            for label, path in targets:
                if not path.exists():
                    continue
                size = path.stat().st_size
                pos = positions.get(label, 0)
                if size < pos:
                    pos = 0  # file rotated or truncated
                if size > pos:
                    with path.open("r", encoding="utf-8", errors="replace") as fh:
                        fh.seek(pos)
                        chunk = fh.read()
                        positions[label] = fh.tell()
                    for line in chunk.splitlines(keepends=True):
                        prefix = f"[{label}] " if multi else ""
                        sys.stdout.write(prefix + line)
                    any_output = True
            if any_output:
                sys.stdout.flush()
            time.sleep(0.3)
    except KeyboardInterrupt:
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chege-agent",
        description="Chege Agent — local-only AI coding agent harness.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"chege-agent {__version__}",
    )
    sub = parser.add_subparsers(dest="command")

    serve_p = sub.add_parser("serve", help="Start the Chege Agent web server")
    serve_p.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    serve_p.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000)")
    serve_p.add_argument(
        "--sandbox",
        choices=("auto", "docker", "local"),
        default="auto",
        help="Execution sandbox: auto (use Docker if available, else local), docker, or local",
    )
    serve_p.add_argument("--open", action="store_true", help="Open the WebUI in your default browser")
    serve_p.add_argument(
        "--log-level",
        default="info",
        choices=("debug", "info", "warning", "error"),
        help="Server log verbosity (default: info)",
    )
    serve_p.add_argument("--reload", action="store_true", help="Enable auto-reload (source installs only)")
    serve_p.set_defaults(func=cmd_serve)

    logs_p = sub.add_parser("logs", help="View Chege Agent, llama.cpp, or modelctl logs")
    logs_p.add_argument("--app", action="store_true", help="Show Chege Agent app logs")
    logs_p.add_argument("--llama", action="store_true", help="Show llama.cpp server logs")
    logs_p.add_argument("--modelctl", action="store_true", help="Show modelctl download/switch logs")
    logs_p.add_argument("--all", action="store_true", help="Show all log streams together")
    logs_p.add_argument("-n", "--lines", type=int, default=50, help="Number of trailing lines to show (default: 50)")
    logs_p.add_argument("-f", "--follow", action="store_true", help="Follow log output live")
    logs_p.set_defaults(func=cmd_logs)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
