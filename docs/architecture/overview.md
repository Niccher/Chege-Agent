# Architecture Overview

Chege Agent is an autonomous, self-hosted AI pair programmer designed to operate with local or remote LLMs while enforcing strict security boundaries around workspace execution. It is single-user and local-only: the service binds to the loopback interface and has no authentication, users, or tenants. The canonical local URL is `http://127.0.0.1:8000/` (configurable via `CHEGE_PORT`).

This is a **self-contained, single-repository full-stack system** (no separate sibling repos are required). It starts lightweight on SQLite + local GGUF and scales cleanly to PostgreSQL 16 (`--with-postgres`), 11 cloud frontier LLM providers, per-project isolated Docker sandboxes, and external MCP servers.

---

## 1. Container & Component Diagram

```mermaid
flowchart TB
    subgraph Clients ["Client Layer"]
        Browser["Web Browser (WebUI)\nAdminLTE 4 / Bootstrap 5.3 / Vanilla JS"]
    end

    subgraph Host ["Docker Compose Network (chege-net)"]
        subgraph Proxy ["Security Boundary"]
            DSP["chege-agent-docker-proxy\n(tecnativa/docker-socket-proxy)\nNETWORKS=0, VOLUMES=0"]
        end

        subgraph CoreApp ["Core Application (chege-agent-web / chege-agent-local-web)"]
            FastAPI["FastAPI ASGI Server (Python 3.12)\nUvicorn :8000 (host 127.0.0.1:8000)"]
            AgentLoop["RunManager, LoopGuard & ThinkingLoopGuard\nAuto-Compaction, Auto-Verify, Subagent"]
            ToolRegistry["Tool Registry\n26 Built-in Tools + Dynamic MCP Tools"]
            Governance["Tool Governance\nSchema filtering + execution guards\nPer-run grants & project policies"]
            EventBus["EventManager\nDB-derived per-run sequence\nrun.phase + Activity SSE"]
        end

        subgraph Storage ["Persistent State"]
            DB[("SQLite WAL (./var/data/chege.db)\nor Optional PostgreSQL 16 (--with-postgres)")]
            Workdir[("Workspace Root (/app/workdir/)\nPer-Project Git Repositories")]
        end
    end

    subgraph Sandboxes ["Per-Project Sandboxes (--network none)"]
        Sbx["chege-agent-sandbox-&lt;slug&gt;\nDebian / Fedora / Rocky / Alpine\nUID 10001, RO rootfs"]
    end

    subgraph LLM ["Inference, Model Control & MCP"]
        LlamaCPP["llama.cpp (llama_cpp)\nhost.docker.internal:8080/v1"]
        ModelCtl["scripts/modelctl.py\nhost.docker.internal:8081"]
        Ollama["Ollama (ollama)\nhost.docker.internal:11434"]
        Cloud["11 Cloud Frontier Providers\n(OpenAI, DeepSeek, Gemini, Anthropic, ...)"]
        MCP["External MCP Servers\n(stdio / sse / streamable_http)"]
    end

    Browser -->|HTTP REST & SSE| FastAPI
    FastAPI --> EventBus
    FastAPI --> DB
    FastAPI --> AgentLoop
    AgentLoop -->|Unified context budget| ToolRegistry
    ToolRegistry --> Governance
    Governance --> DB
    AgentLoop -->|Inference Queries| LlamaCPP
    FastAPI -->|GGUF download & switch| ModelCtl
    AgentLoop -->|Inference Queries| Ollama
    AgentLoop -->|HTTPS + API key| Cloud
    ToolRegistry -->|Dynamic mcp__* calls| MCP
    ToolRegistry -->|Safe Path Operations| Workdir
    ToolRegistry -->|Containerized Exec| DSP
    DSP -->|Spawn & exec| Sbx
    Sbx -.->|Bind mount| Workdir
```

Only `chege-agent-local-web` is recreated by `bash scripts/deploy.sh --isolated`; the default host mapping is `127.0.0.1:8000` → container `8000` (configurable via `CHEGE_PORT`). All REST routes are `/api/v1/*` and there is no authentication layer.

---

## 2. Component Directory Map

| Component | Directory | Runtime / Tech | Purpose |
|---|---|---|---|
| **API Routers** | `src/chege_agent/api/v1/` | FastAPI / Pydantic | Exposes `/api/v1/*` REST endpoints for projects, sessions (including fork and todos), runs, files (tree & preview inspector), tools, MCP servers, notifications, sandboxes, settings, models, and providers. |
| **Agent Engine** | `src/chege_agent/agent/` | Python 3.12 | Orchestrates prompt assembly, `LoopGuard` / `ThinkingLoopGuard`, Auto-Compaction, Auto-Verify, step checkpoints, and a unified context budget. |
| **Tool Registry** | `src/chege_agent/tools/` | Python 3.12 | Implements **26 built-in tools** (file, AST outline/symbol, exec, package install, background processes, git, search, skills, subagent, memory, web) plus dynamic MCP (`mcp__*`) tools; disabled tools are blocked here at execution time. |
| **Tool Governance** | `src/chege_agent/tools/` + `src/chege_agent/db/` | SQLModel / Python | `/tools` page and `GET/PATCH /api/v1/tools*` APIs backed by `tool_settings` and `tool_grants` tables; schema filtering plus mandatory execution guards and per-run `prompt_once` grants. |
| **Sandbox Subsystem** | `src/chege_agent/sandbox/` | Docker API / Subprocess | Enforces per-project container isolation (Debian 13 slim / Fedora 41 / Rocky 9 / Alpine 3.21), idle reaping, and `SandboxEvent` auditing. |
| **Providers** | `src/chege_agent/providers/` | httpx / ollama-python | Normalizes tool schemas, vision attachments, and streaming output across `llama_cpp`, `ollama`, and 11 named cloud OpenAI-compatible providers. |
| **Event Bus** | `src/chege_agent/events/` | Python Asyncio | Manages real-time SSE with DB-derived per-run sequence numbers, `Last-Event-ID` replay, keep-alive pings, `run.phase` updates, and the Activity feed. |
| **Database** | `src/chege_agent/db/` | SQLModel / SQLite or PostgreSQL 16 | Persists relational state (projects, sessions, messages, runs, tool calls, tool settings, tool grants, sandbox events, notifications, and SSE events). |
| **Web UI** | `src/chege_agent/webui/` | AdminLTE 4 / Vanilla JS / Bootstrap 5.3 | Offline-ready multi-page UI with syntax highlighting, diff rendering, Markdown/Image/PDF File Inspector, `/tools` governance + MCP, `/notifications` Alerts, `/models`, and `/status` sandbox controls. |

---

## 3. Trust Boundaries & Security Principles

1. **Host Isolation**: The Chege Agent application container does not mount the host Docker socket directly. Instead, it communicates with `chege-agent-docker-proxy`, which strictly denies network and volume management endpoints.
2. **Path Traversal Defense**: All file tools enforce `_safe_path()` checks against `/app/workdir/{project_slug}`. Symbolic links escaping the workspace root are rejected.
3. **Approval Safety Gates**: Approvals default to `auto_edit`; ordinary writes and exact safe commands are auto-approved while destructive writes are always gated. `ask_all` and `full_auto` are selectable per run (`policy_mode`), but tool governance always applies first: disabled tools block and `prompt_once` grants are required even in `full_auto`. An automatic checkpoint is taken before every run.
4. **Tool Governance**: Disabled tools are absent from the schemas sent to the model and are blocked by a mandatory execution guard, so a text-protocol tool-call injection cannot re-enable them. `grant_mode=prompt_once` requires a recorded, per-run user grant before that tool executes; grants are auditable in `tool_grants`. `ApprovalPolicy` is not used for grants.
5. **Loop Protection**: The `LoopGuard` detector detects identical repetitive tool calls and terminates stalled loops before token exhaustion.
