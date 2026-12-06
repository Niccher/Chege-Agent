"""Lifecycle & persistence manager for external MCP (Model Context Protocol) servers.

Supports stdio, SSE, and Streamable HTTP transports. Server configurations are
persisted atomically in ``<data_dir>/mcp_servers.json`` with ``0600`` mode.
Discovered tools are wrapped in ``DynamicMCPTool`` (default ``RiskLevel.EXEC``)
and registered on the global ``ToolRegistry`` under ``mcp__<server>__<tool>``.
"""
from __future__ import annotations

from contextlib import AsyncExitStack
import json
import os
from pathlib import Path
import re
import threading
from typing import Any, Literal
from urllib.parse import urlparse
import uuid

from pydantic import BaseModel, Field

from chege_agent.core.config import get_settings
from chege_agent.core.logging import get_logger
from chege_agent.core.provider_catalog import mask_secret
from chege_agent.tools.base import RiskLevel
from chege_agent.tools.mcp_tools import DynamicMCPTool
from chege_agent.tools.registry import get_tool_registry

logger = get_logger("tools.mcp_manager")

_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,40}$")
_BLOCKED_METADATA_HOSTS = {"169.254.169.254", "metadata.google.internal"}
_CONFIG_LOCK = threading.Lock()


class MCPServerConfig(BaseModel):
    name: str = Field(description="Short server identifier (a-z, 0-9, _, -)")
    transport: Literal["stdio", "sse", "streamable_http"] = Field(default="stdio")
    enabled: bool = Field(default=True)
    # stdio fields
    command: str | None = Field(default=None, description="Executable for stdio transport (e.g. 'npx', 'uvx', 'python3')")
    args: list[str] = Field(default_factory=list, description="CLI arguments for stdio transport")
    env: dict[str, str] = Field(default_factory=dict, description="Optional environment variables for stdio server")
    # http/sse fields
    url: str | None = Field(default=None, description="Server URL for sse or streamable_http transport")
    headers: dict[str, str] = Field(default_factory=dict, description="Optional HTTP headers (e.g. Authorization)")


def validate_server_config(cfg: MCPServerConfig) -> MCPServerConfig:
    """Validate server identifier, transport fields, and SSRF guardrails."""
    name = (cfg.name or "").strip()
    if not _NAME_RE.fullmatch(name):
        raise ValueError("Server name must be 1-40 characters of letters, digits, '_' or '-'.")
    cfg.name = name

    if cfg.transport == "stdio":
        cmd = (cfg.command or "").strip()
        if not cmd or any(c in cmd for c in ("\n", "\r", "\0")):
            raise ValueError("stdio transport requires a valid 'command'.")
        cfg.command = cmd
    else:
        url = (cfg.url or "").strip()
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or not host:
            raise ValueError(f"{cfg.transport} transport requires an http:// or https:// URL.")
        if host in _BLOCKED_METADATA_HOSTS:
            raise ValueError("Cloud metadata URLs are prohibited for MCP servers.")
        cfg.url = url

    return cfg


def mask_server_config(cfg: MCPServerConfig) -> dict[str, Any]:
    """Return a JSON-safe dict with secret env/header values masked."""
    data = cfg.model_dump(mode="json")
    data["env"] = {k: mask_secret(v) for k, v in (cfg.env or {}).items()}
    data["headers"] = {k: mask_secret(v) for k, v in (cfg.headers or {}).items()}
    return data


class _ConnectedServer:
    def __init__(self, config: MCPServerConfig, stack: AsyncExitStack, session: Any, tool_names: list[str]):
        self.config = config
        self.stack = stack
        self.session = session
        self.tool_names = tool_names


class MCPManager:
    """Manages MCP server configs, active client sessions, and dynamic tool registration."""

    def __init__(self, config_path: Path | None = None):
        self._explicit_path = config_path
        self._configs: dict[str, MCPServerConfig] = {}
        self._connected: dict[str, _ConnectedServer] = {}
        self._errors: dict[str, str] = {}

    def _config_path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        return get_settings().data_dir / "mcp_servers.json"

    def load_configs(self) -> dict[str, MCPServerConfig]:
        path = self._config_path()
        configs: dict[str, MCPServerConfig] = {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._configs = {}
            return self._configs

        items = raw.get("servers", []) if isinstance(raw, dict) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                cfg = validate_server_config(MCPServerConfig(**item))
                configs[cfg.name] = cfg
            except Exception as exc:
                logger.warning(f"Skipping invalid MCP server entry: {exc}")
        self._configs = configs
        return self._configs

    def _save_configs(self) -> Path:
        path = self._config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"servers": [c.model_dump(mode="json") for c in self._configs.values()]},
            indent=2,
            sort_keys=True,
        ) + "\n"
        with _CONFIG_LOCK:
            tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            tmp.replace(path)
        return path

    def list_servers(self) -> list[dict[str, Any]]:
        if not self._configs and self._config_path().exists():
            self.load_configs()
        result: list[dict[str, Any]] = []
        for name, cfg in sorted(self._configs.items()):
            conn = self._connected.get(name)
            item = mask_server_config(cfg)
            item["connected"] = conn is not None
            item["tools"] = list(conn.tool_names) if conn else []
            item["tool_count"] = len(conn.tool_names) if conn else 0
            item["error"] = self._errors.get(name)
            result.append(item)
        return result

    async def connect_server(self, cfg: MCPServerConfig) -> dict[str, Any]:
        """Connect to one MCP server, discover tools, and register them in ToolRegistry."""
        await self.disconnect_server(cfg.name)
        self._errors.pop(cfg.name, None)

        if not cfg.enabled:
            return {"name": cfg.name, "connected": False, "tools": [], "error": None}

        stack = AsyncExitStack()
        try:
            from mcp import ClientSession

            if cfg.transport == "stdio":
                from mcp.client.stdio import StdioServerParameters, stdio_client

                params = StdioServerParameters(
                    command=cfg.command or "",
                    args=list(cfg.args or []),
                    env=dict(cfg.env) if cfg.env else None,
                )
                read_stream, write_stream = await stack.enter_async_context(stdio_client(params))
            elif cfg.transport == "sse":
                from mcp.client.sse import sse_client

                read_stream, write_stream = await stack.enter_async_context(
                    sse_client(cfg.url or "", headers=cfg.headers or None)
                )
            else:
                import httpx
                from mcp.client.streamable_http import streamable_http_client

                http_client = None
                if cfg.headers:
                    http_client = await stack.enter_async_context(
                        httpx.AsyncClient(headers=dict(cfg.headers))
                    )
                transport_ctx = await stack.enter_async_context(
                    streamable_http_client(cfg.url or "", http_client=http_client)
                )
                read_stream, write_stream = transport_ctx[0], transport_ctx[1]

            session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
            await session.initialize()
            listed = await session.list_tools()

            registry = get_tool_registry()
            registered_names: list[str] = []
            for raw_tool in getattr(listed, "tools", []) or []:
                t_name = getattr(raw_tool, "name", "")
                if not t_name:
                    continue
                t_desc = getattr(raw_tool, "description", "") or f"MCP tool {t_name}"
                t_schema = getattr(raw_tool, "inputSchema", None) or {"type": "object", "properties": {}}
                wrapped = DynamicMCPTool(
                    server_name=cfg.name,
                    tool_name=t_name,
                    description=t_desc,
                    input_schema=t_schema,
                    client=session,
                    risk=RiskLevel.EXEC,
                )
                registry.register(wrapped)
                registered_names.append(wrapped.name)

            self._connected[cfg.name] = _ConnectedServer(cfg, stack, session, registered_names)
            logger.info(f"Connected MCP server '{cfg.name}' ({cfg.transport}): {len(registered_names)} tool(s)")
            return {"name": cfg.name, "connected": True, "tools": registered_names, "error": None}
        except Exception as exc:
            await stack.aclose()
            err_msg = str(exc).strip() or type(exc).__name__
            self._errors[cfg.name] = err_msg
            logger.warning(f"Failed to connect MCP server '{cfg.name}': {err_msg}")
            return {"name": cfg.name, "connected": False, "tools": [], "error": err_msg}

    async def disconnect_server(self, name: str) -> None:
        get_tool_registry().unregister_prefix(f"mcp__{name}__")
        conn = self._connected.pop(name, None)
        if conn is not None:
            try:
                await conn.stack.aclose()
            except Exception as exc:
                logger.warning(f"Error closing MCP server '{name}': {exc}")

    async def upsert_server(self, cfg: MCPServerConfig) -> dict[str, Any]:
        validated = validate_server_config(cfg)
        if not self._configs and self._config_path().exists():
            self.load_configs()

        # Preserve existing secret values if the caller echoed back masked placeholders.
        existing = self._configs.get(validated.name)
        if existing:
            for k, v in list(validated.env.items()):
                if k in existing.env and v == mask_secret(existing.env[k]):
                    validated.env[k] = existing.env[k]
            for k, v in list(validated.headers.items()):
                if k in existing.headers and v == mask_secret(existing.headers[k]):
                    validated.headers[k] = existing.headers[k]

        self._configs[validated.name] = validated
        self._save_configs()
        status = await self.connect_server(validated)
        item = mask_server_config(validated)
        item.update({
            "connected": status["connected"],
            "tools": status["tools"],
            "tool_count": len(status["tools"]),
            "error": status["error"],
        })
        return item

    async def remove_server(self, name: str) -> bool:
        if not self._configs and self._config_path().exists():
            self.load_configs()
        if name not in self._configs:
            return False
        await self.disconnect_server(name)
        self._configs.pop(name, None)
        self._errors.pop(name, None)
        self._save_configs()
        return True

    async def reload_server(self, name: str) -> dict[str, Any]:
        if not self._configs and self._config_path().exists():
            self.load_configs()
        cfg = self._configs.get(name)
        if not cfg:
            raise KeyError(f"MCP server '{name}' not found.")
        status = await self.connect_server(cfg)
        item = mask_server_config(cfg)
        item.update({
            "connected": status["connected"],
            "tools": status["tools"],
            "tool_count": len(status["tools"]),
            "error": status["error"],
        })
        return item

    async def startup(self) -> None:
        self.load_configs()
        for cfg in list(self._configs.values()):
            if cfg.enabled:
                await self.connect_server(cfg)

    async def shutdown(self) -> None:
        for name in list(self._connected.keys()):
            await self.disconnect_server(name)


_global_mcp_manager: MCPManager | None = None


def get_mcp_manager() -> MCPManager:
    global _global_mcp_manager
    if _global_mcp_manager is None:
        _global_mcp_manager = MCPManager()
    return _global_mcp_manager
