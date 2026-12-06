from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from chege_agent.main import create_app
from chege_agent.tools.base import ToolContext
from chege_agent.tools.mcp_manager import MCPManager, MCPServerConfig, get_mcp_manager
from chege_agent.tools.mcp_tools import DynamicMCPTool
from chege_agent.tools.registry import ToolRegistry


def test_mcp_config_validation_and_masking(tmp_path: Path):
    cfg_path = tmp_path / "mcp_servers.json"
    mgr = MCPManager(config_path=cfg_path)

    app = create_app()
    app.dependency_overrides[get_mcp_manager] = lambda: mgr
    client = TestClient(app)

    # Reject invalid server name
    r = client.post("/api/v1/mcp", json={"name": "../bad", "transport": "stdio", "command": "echo"})
    assert r.status_code == 400

    # Reject cloud metadata URL SSRF
    r = client.post(
        "/api/v1/mcp",
        json={"name": "meta", "transport": "sse", "url": "http://169.254.169.254/latest/meta-data"},
    )
    assert r.status_code == 400

    # Save a disabled stdio server with secret env -> persisted with 0600 and masked in API
    r = client.post(
        "/api/v1/mcp",
        json={
            "name": "demo_mcp",
            "transport": "stdio",
            "enabled": False,
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-memory"],
            "env": {"GITHUB_TOKEN": "ghp_123456789012345678901234567890123456"},
        },
    )
    assert r.status_code == 200
    server = r.json()["server"]
    assert server["name"] == "demo_mcp"
    assert server["connected"] is False
    assert "12345678901234567890" not in server["env"]["GITHUB_TOKEN"]
    assert (cfg_path.stat().st_mode & 0o777) == 0o600

    # List & reload & delete
    listed = client.get("/api/v1/mcp").json()["servers"]
    assert len(listed) == 1 and listed[0]["name"] == "demo_mcp"

    reloaded = client.post("/api/v1/mcp/demo_mcp/reload")
    assert reloaded.status_code == 200

    deleted = client.delete("/api/v1/mcp/demo_mcp")
    assert deleted.status_code == 200
    assert client.get("/api/v1/mcp").json()["servers"] == []


@pytest.mark.asyncio
async def test_dynamic_mcp_tool_scrubs_secrets_and_registry_unregisters(tmp_path: Path):
    class FakeMCPClient:
        async def call_tool(self, tool_name, args):
            return SimpleNamespace(
                content=[SimpleNamespace(text="result: AIzaSyD-1234567890abcdefghijklmnopqrstu")],
                isError=False,
            )

    tool = DynamicMCPTool(
        server_name="docs",
        tool_name="fetch",
        description="Fetch doc",
        input_schema={"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
        client=FakeMCPClient(),
    )
    ctx = ToolContext(
        project_slug="demo",
        workspace_root=tmp_path,
        session_id="s1",
        run_id="r1",
        sandbox=None,
        db=None,
    )
    res = await tool.run(ctx, tool.args_model(q="hello"))
    assert "AIzaSyD-1234567890" not in res.content
    assert "[REDACTED_GOOGLE_KEY]" in res.content

    reg = ToolRegistry()
    base_count = len(reg.list_tools())
    reg.register(tool)
    assert reg.get("mcp__docs__fetch") is tool
    removed = reg.unregister_prefix("mcp__docs__")
    assert removed == 1
    assert reg.get("mcp__docs__fetch") is None
    assert len(reg.list_tools()) == base_count
