"""REST API for managing external MCP (Model Context Protocol) servers."""
from fastapi import APIRouter, Depends, HTTPException

from chege_agent.tools.mcp_manager import MCPManager, MCPServerConfig, get_mcp_manager

router = APIRouter(prefix="/mcp", tags=["mcp"])


@router.get("")
def list_mcp_servers(mgr: MCPManager = Depends(get_mcp_manager)):
    """List configured MCP servers with masked credentials and live tool counts."""
    return {"servers": mgr.list_servers()}


@router.post("")
async def upsert_mcp_server(
    request: MCPServerConfig,
    mgr: MCPManager = Depends(get_mcp_manager),
):
    """Create or update an MCP server configuration and connect if enabled."""
    try:
        server = await mgr.upsert_server(request)
        return {"status": "ok", "server": server}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/{name}/reload")
async def reload_mcp_server(name: str, mgr: MCPManager = Depends(get_mcp_manager)):
    """Reconnect to a configured MCP server and refresh its registered tools."""
    try:
        server = await mgr.reload_server(name)
        return {"status": "ok", "server": server}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.delete("/{name}")
async def delete_mcp_server(name: str, mgr: MCPManager = Depends(get_mcp_manager)):
    """Disconnect an MCP server, unregister its tools, and remove its config."""
    removed = await mgr.remove_server(name)
    if not removed:
        raise HTTPException(status_code=404, detail=f"MCP server '{name}' not found.")
    return {"status": "deleted", "name": name}
