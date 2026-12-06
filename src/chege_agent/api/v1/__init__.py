from fastapi import APIRouter
from chege_agent.api.v1.activity_router import router as activity_router
from chege_agent.api.v1.events_router import router as events_router
from chege_agent.api.v1.files_router import router as files_router
from chege_agent.api.v1.mcp_router import router as mcp_router
from chege_agent.api.v1.models_router import router as models_router
from chege_agent.api.v1.notifications_router import router as notifications_router
from chege_agent.api.v1.projects_router import router as projects_router
from chege_agent.api.v1.runs_router import router as runs_router
from chege_agent.api.v1.sandboxes_router import router as sandboxes_router
from chege_agent.api.v1.sessions_router import router as sessions_router
from chege_agent.api.v1.settings_router import router as settings_router
from chege_agent.api.v1.tools_router import router as tools_router
from chege_agent.api.v1.providers import router as providers_router

# Canonical versioned REST API. /api/v1 is the ONLY API prefix.
api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(activity_router)
api_v1_router.include_router(projects_router)
api_v1_router.include_router(sessions_router)
api_v1_router.include_router(runs_router)
api_v1_router.include_router(sandboxes_router)
api_v1_router.include_router(events_router)
api_v1_router.include_router(files_router)
api_v1_router.include_router(mcp_router)
api_v1_router.include_router(settings_router)
api_v1_router.include_router(models_router)
api_v1_router.include_router(notifications_router)
api_v1_router.include_router(providers_router)
api_v1_router.include_router(tools_router)
