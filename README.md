# 🤖 Chege Agent

> **Status: Active Work in Progress (WIP)** — Chege Agent is an open-source **hobby & personal passion project** built with clean, modular engineering so it can **scale from a single laptop to larger workloads and datasets**. Fellow coders, tinkerers, and contributors are warmly welcome to join in, open issues, and submit Pull/Merge Requests against the `dev` branch!

A personal, self-hostable, local-first AI coding agent. Chege Agent creates isolated project workspaces, talks to local or cloud LLMs, streams reasoning and tool calls live over SSE, asks before risky actions, and lets you inspect diffs and roll back automatically created Git checkpoints.

**No login, no users, no tenants.** The service binds to `127.0.0.1` by default; anything that can reach the port has full access. The canonical local URL is **http://127.0.0.1:8000/**.

**If you only need to run the system, this page is enough.**  
Software engineers & contributors: [docs/README.md](docs/README.md) · [CONTRIBUTING.md](CONTRIBUTING.md).

---

## Hobby Project, Architected to Scale

Chege Agent started as a hands-on hobby project built for **solo developers and small trusted groups (~1–20 people, such as family members or a small dev lab)** who want a transparent, hackable coding agent without vendor lock-in. At the same time, its boundaries are engineered to scale cleanly via Docker when users, data, or model workloads grow:

- **Storage scaling:** Starts zero-config on embedded **SQLite (WAL mode)** at `./var/data/chege.db` and switches with one flag (`--with-postgres`) to an internal **PostgreSQL 16** database (pooled via SQLAlchemy + `psycopg`).
- **Docker scaling (1–20 users → larger scale):** Scale vertically for ~5–20 users by giving `chege-agent-web` and `postgres` higher Docker CPU/RAM limits behind a TLS + authenticating reverse proxy; scale horizontally beyond 20 users with stateless web replicas, PgBouncer + PostgreSQL Row-Level Security (RLS), and Redis Pub/Sub for cross-replica SSE.
- **Privacy & data governance:** Local `llama.cpp`/Ollama inference keeps all code and prompts strictly on-premise (zero external egress), with secret scrubbing and per-project workspace/sandbox isolation today—and a full multi-tenant isolation blueprint (per-tenant `tenant_id` scoping + RLS + isolated workspaces/secret vaults to prevent data mixups) documented in [docs/architecture/scaling-and-governance.md](docs/architecture/scaling-and-governance.md).
- **Long-context & multi-step resilience:** Uses **Auto-Compaction** (summarizing older turns at ~75% context budget), **AST symbol navigation** (`file_outline`, `find_symbol`), a read-only **Research Subagent** (`spawn_subagent`), DB-backed **SSE event replay** (`Last-Event-ID`), and external **MCP server** integration.

---

## Repository Topology & External Interactions

This is a **self-contained, single-repository full-stack project**—there are no separate sibling repositories required to build or run Chege Agent. The FastAPI backend, vendored AdminLTE 4 Web UI, CLI (`chege-agent`), Docker Compose/sandbox definitions, and host `llama.cpp` / `modelctl.py` helper scripts all live in this repo.

At runtime, Chege Agent interacts with:
1. **Its own Docker containers** (`chege-agent-web`, `docker-socket-proxy`, per-project `chege-agent-sandbox-<slug>`, and optional `chege-agent-postgres`).
2. **Host inference & model-control services** (`llama-server` on `:8080`, `scripts/modelctl.py` on `:8081`, or `ollama` on `:11434`, reached via `host.docker.internal`).
3. **Optional external services** (user-configured Cloud LLM APIs over HTTPS and external MCP servers over `stdio`, `sse`, or `streamable_http`).

---

## Tech Stack

| Layer | Technology | What It Does |
|---|---|---|
| **Backend API & Agent Core** | Python 3.12, FastAPI, Uvicorn, Pydantic v2 | Async `/api/v1/*` REST API, SSE event streaming, agent loop (`RunManager`), `LoopGuard` / `ThinkingLoopGuard`, `ApprovalEngine`, and Auto-Compaction. |
| **Database & ORM** | SQLModel, SQLite (WAL) / PostgreSQL 16 (`psycopg`) | Persists projects, sessions, messages, runs, tool calls, tool governance (`tool_settings`, `tool_grants`), `sandbox_events`, notifications, and ordered SSE events. |
| **Web UI** | AdminLTE 4, Bootstrap 5.3, Vanilla JS | Offline-ready multi-page UI (all vendor assets—marked, DOMPurify, highlight.js, diff2html—vendored locally under `src/chege_agent/webui/assets/`). |
| **Sandboxing & Containers** | Docker Engine, Compose v2, `docker` SDK, `tecnativa/docker-socket-proxy` | Isolates per-project command execution (`--network none`, UID `10001`, read-only rootfs, Debian 13 slim / Fedora 41 / Rocky 9 / Alpine 3.21) without mounting `/var/run/docker.sock` in the app. |
| **LLM & Tool Protocols** | `httpx`, `ollama`, `mcp` SDK, `pypdf` | Unified provider layer for `llama.cpp`, Ollama, and 11 cloud providers; dynamic `mcp__*` tool discovery; PDF/DOCX/image document inspection. |
| **CLI & Packaging** | `hatchling`, `chege-agent` CLI, PyInstaller (`packaging/chege-agent.spec`) | Native CLI (`chege-agent serve`, `logs`, `--version`) and optional standalone binary builds. |
| **Testing & Quality** | `pytest`, `pytest-asyncio`, `ruff` | Unit and integration test suites (138 tests) with mock LLM providers and isolated `LocalSandbox` fixtures. |

---

## Container & Service Architecture

```mermaid
flowchart LR
    Browser["Browser (AdminLTE 4 WebUI)"]

    subgraph Compose ["Docker Compose Network (chege-net)"]
        Web["chege-agent-web\nFastAPI + Uvicorn :8000\n(Bound 127.0.0.1:8000)"]
        Proxy["docker-socket-proxy\nRestricted Docker API :2375\n(NETWORKS=0, VOLUMES=0)"]
        PG[("Optional: postgres\nPostgreSQL 16\n(Internal :5432)")]
    end

    subgraph Sandboxes ["Per-Project Sandboxes (--network none)"]
        Sbx["chege-agent-sandbox-&lt;slug&gt;\nDebian / Fedora / Rocky / Alpine\nUID 10001, RO rootfs"]
    end

    subgraph Host ["Host Machine (via host.docker.internal)"]
        Llama["llama-server :8080\n(GGUF Inference)"]
        ModelCtl["scripts/modelctl.py :8081\n(GGUF Download & Switch)"]
        Ollama["Ollama :11434\n(Optional Local Runner)"]
        FS[("Host Volumes\n./var/data, ./var/workdir, ./var/logs")]
    end

    subgraph External ["Optional External Integrations"]
        Cloud["11 Cloud LLM APIs\n(OpenAI, DeepSeek, Gemini, Anthropic, ...)"]
        MCP["External MCP Servers\n(stdio / sse / streamable_http)"]
    end

    Browser -->|"HTTP REST + SSE"| Web
    Web -->|"Container lifecycle & exec"| Proxy
    Proxy -->|"Spawn / exec"| Sbx
    Web -.->|"--with-postgres"| PG
    Web -->|"Bind mount / SQLite"| FS
    Sbx -->|"Project workspace mount"| FS
    Web -->|"Chat completions"| Llama
    Web -->|"GGUF management"| ModelCtl
    Web -.->|"Optional"| Ollama
    Web -.->|"HTTPS + API key"| Cloud
    Web -.->|"Dynamic mcp__* tools"| MCP
```

| Container / Process | Network & Port | Interacts With | Purpose |
|---|---|---|---|
| `chege-agent-web` (`chege-agent-local-web` in `--isolated`) | `127.0.0.1:${CHEGE_PORT:-8000}` → `:8000` | Browser, `docker-socket-proxy`, SQLite/Postgres, host LLMs, Cloud LLMs, MCP | Runs FastAPI, WebUI, agent engine, tool governance, and SSE event bus. |
| `chege-agent-docker-proxy` | `chege-net` internal `:2375` | `chege-agent-web` ↔ `/var/run/docker.sock` (RO) | Restricts Docker API access (`CONTAINERS=1`, `EXEC=1`, `IMAGES=1`, `BUILD=1`; blocks `NETWORKS=0`, `VOLUMES=0`). |
| `chege-agent-sandbox-<slug>` | `--network none` (no network) | Spawned by proxy; mounts `./var/workdir/<slug>` | Executes shell commands, package installs, and Auto-Verify tests in isolation. |
| `chege-agent-postgres` *(optional)* | `chege-net` internal `:5432` | `chege-agent-web` | Persistent PostgreSQL 16 database when deployed with `--with-postgres`. |
| Host `llama-server` & `modelctl.py` | Host `:8080` & `:8081` | `chege-agent-web` via `host.docker.internal` | Default local GGUF inference server and GGUF download/model-switch controller. |

For deeper diagrams, sequences, and threat modeling, see [docs/architecture/overview.md](docs/architecture/overview.md) and [docs/architecture/communication.md](docs/architecture/communication.md).

---

## What's Included (v0.3.1)

- **Tool governance, MCP & activity** — **26 built-in tools** plus dynamically discovered **MCP (`mcp__*`) tools** from external `stdio`/`sse`/`streamable_http` MCP servers, with plain-language purposes, risk categories, enable/disable toggles, `prompt_once` grants, and a persistent **Recent tool activity** table.
- **AST navigation, Skills & Auto-Compaction** — `file_outline` and `find_symbol` navigate Python/JS/TS/Go/Rust/JVM/C codebases without reading entire files; `.chege/skills/` playbooks load on demand via `read_skill`; **Auto-Compaction** summarizes older turns at ~75% context budget.
- **Read-only Research Subagent & Auto-Verify Loop** — `spawn_subagent` delegates broad codebase exploration to an isolated read-only subagent; per-project **Auto-Verify** (`verify_command`) runs tests in the sandbox after edits and feeds failures back until green.
- **Interactive `ask_user` & Per-Project Policies** — `ask_user` pauses runs cleanly (`awaiting_input`) for inline answers, and each project supports per-tool `Allow / Ask / Deny` overrides (subordinate to global governance).
- **Tree-style file browser & rich Workspace File Inspector** — expandable Linux `tree`-style view (`GET /api/v1/files/tree`) with path containment, Markdown Preview/Source rendering, native Image viewer, and PDF/DOCX text extraction (`/api/v1/files/preview`).
- **Multi-file image & document attachments** — attach, paste (`Ctrl+V`), or drag-and-drop images (`PNG`, `JPEG`, `WEBP`, `GIF`) and documents (`PDF`, `DOCX`, `TXT`, `MD`, `CSV`, `JSON`, `YAML`, code) directly into the composer, with local vision delegation via `inspect_image`.
- **Sequential 1-at-a-time approvals & multi-distro sandboxes** — queues approval-required commands one at a time (`Approval 1 of N`); supports Debian 13 slim (`apt`/`pip`), `fedora:41`, `rockylinux:9-minimal` (`dnf`/`microdnf`), and `alpine:3.21` (`apk`) with persistent `SandboxEvent` tracking and prune controls on `/status`.
- **Frontier & local providers** — supports `llama_cpp` (GGUF), `ollama`, and 11 named cloud providers with per-provider config profiles (`var/data/settings.json`, mode `0600`), token validation, and strict cross-provider `tool_calls` sanitization.
- **Visible run phase, reasoning, Alerts & SSE replay** — live phase indicator, chronological Reasoning accordions with `ThinkingLoopGuard`, `/notifications` Alerts center, and resilient SSE replay via `Last-Event-ID`.

---

## Pages (Local App)

Once running locally at `http://127.0.0.1:8000/`:

| Page | Local URL | Purpose |
|---|---|---|
| **Landing page** | `http://127.0.0.1:8000/` | Overview, 60-second quickstart, safety model, navigation |
| **Playground** | `http://127.0.0.1:8000/app` | Chat, deep links (`/app/c/<id>`, `/app/p/<slug>`), streamed reasoning/activity, tree Files & Inspector, approvals, diffs |
| **Tools** | `http://127.0.0.1:8000/tools` | Review all 26 built-in tools + external MCP servers; enable/disable, `prompt_once` grants, tool history |
| **Alerts** | `http://127.0.0.1:8000/notifications` | Persistent SQLite Notification Center for run, model, and system alerts |
| **Settings console** | `http://127.0.0.1:8000/settings` | Tooltips on every control, sandbox settings, provider profiles & token diagnostics, agent defaults |
| **Models** | `http://127.0.0.1:8000/models` | Capability badges, curated Ollama & Hugging Face GGUF catalogs, downloads, active-model switching |
| **How it works** | `http://127.0.0.1:8000/guide` | Project → session → run → approve → inspect/revert walkthrough |
| **Setup & config** | `http://127.0.0.1:8000/setup` | Deploy flags, providers, database choices, SSH tunnel |
| **API reference** | `http://127.0.0.1:8000/api` | `/api/v1` route and status-code reference |
| **Safety model** | `http://127.0.0.1:8000/security` | Loopback boundary, sandbox, approvals, checkpoints |
| **System status** | `http://127.0.0.1:8000/status` | Live health, provider/tool status, and sandbox container/image lifecycle manager |
| **Swagger UI** | `http://127.0.0.1:8000/docs` | Interactive OpenAPI (`/api/v1/openapi.json`) |
| **Health** | `GET http://127.0.0.1:8000/healthz` | Liveness probe (`/readyz` for DB readiness) |

---

## Prerequisites

- **Docker Engine 24+** and **Docker Compose v2** (`sudo systemctl start docker`).
- A model endpoint. **The default is `llama.cpp` on `:8080`**, served from official **precompiled binaries** (nothing compiled locally). Ollama on `:11434` and 11 cloud providers also work.

```bash
# Default: llama.cpp via official precompiled binary + local GGUF
# (downloads the binary once; uses CHEGE_LLAMACPP_MODEL from .env,
#  or downloads a small Qwen2.5-1.5B GGUF if unset)
bash scripts/llamacpp.sh start
bash scripts/llamacpp.sh status   # stop | restart | logs | install | model

# Alternative: Ollama on :11434
OLLAMA_HOST=0.0.0.0:11434 ollama serve
bash scripts/deploy.sh --with-ollama
```

---

## Local Models, GGUF Quantization & Frontier Cloud APIs

Chege Agent runs **100% locally by default** and also supports **11 cloud frontier LLM providers** when you supply an API key.

### Default GGUF Model & Why `Q4_K_M` Quantization Is Used

- **Auto-fallback default (`scripts/llamacpp.sh`):** When `CHEGE_LLAMACPP_MODEL` is unset, `llamacpp.sh` downloads `Qwen2.5-1.5B-Instruct-GGUF` (`qwen2.5-1.5b-instruct-q4_k_m.gguf`, **1.5B parameters**, **`Q4_K_M`**, ~1.1 GB) so first-time CPU-only machines can boot quickly with ~2 GB RAM.
- **Recommended local models (`/models` catalog):** **`Qwen3-8B-Q4_K_M.gguf`** (8.2B, ~5.0 GB) and **`qwen2.5-coder-7b-instruct-q4_k_m.gguf`** (7.6B, ~4.7 GB) for `llama.cpp`; **`qwen3:8b`**, **`qwen2.5-coder:7b`**, and vision models **`qwen2.5vl:3b` / `qwen2.5vl:7b`** for Ollama.
- **Why `Q4_K_M` (4-bit K-quant medium)?** `Q4_K_M` compresses model weights to ~0.6 bytes per parameter while keeping critical attention/output layers at higher precision. It is the practical sweet spot for consumer laptops and workstations: it retains ~95–98% of FP16 coding accuracy while fitting comfortably in 8–16 GB RAM (or 6–8 GB VRAM) with fast token generation.

### Upgrading to Larger Parameter Models & Lighter Quantization

| Upgrade Path | What You Gain | Trade-off |
|---|---|---|
| **Larger parameter count** (`14B`, `32B`, `70B+` vs. `1.5B–8B`) | Dramatically stronger multi-step planning, far fewer malformed JSON tool calls, deeper codebase comprehension, and fewer hallucinations. | Requires significantly more RAM/VRAM (e.g., 20–48+ GB) and runs slower without a dedicated GPU. |
| **Lighter quantization** (`Q5_K_M`, `Q6_K`, `Q8_0`, `FP16` vs. `Q4_K_M`) | Lower quantization noise, sharper syntax/edge-case fidelity, and improved long-context recall on complex refactors. | ~25–100%+ larger GGUF file size and memory footprint per model. |

### Using Frontier Cloud Models (API Key Required)

When you need frontier-class reasoning (OpenAI GPT, Anthropic Claude, Google Gemini, DeepSeek, xAI Grok, Mistral, Groq, OpenRouter, Together AI, Perplexity, or a Custom OpenAI-compatible gateway), configure your **API key** in the [Settings console](http://127.0.0.1:8000/settings) (or via `CHEGE_<PROVIDER>_API_KEY` in `.env`). Keys saved in Settings are stored per provider in `var/data/settings.json` (`0600`) and always masked in API responses.

---

## Installation & One-Command Deploy

### Option A — `git clone` (Recommended for Operators & Developers)

Cloning is the primary recommended path—it keeps updates effortless (`git pull`), supports branch switching (`dev` / `main`), and embeds Git commit metadata in `/healthz`:

```bash
git clone https://github.com/Niccher/Chege-Agent.git
cd Chege-Agent
bash scripts/deploy.sh --isolated
```

### Option B — GitHub Release Archive (`.zip` / `.tar.gz`) or Standalone Binary

Every Git release tag (e.g., `v0.3.1`) automatically provides a pinned source `.zip` / `.tar.gz` under **GitHub → Releases** for users who prefer not to use Git. Developers can also build a standalone binary locally with `make build-binary` (PyInstaller via `packaging/chege-agent.spec`).

`--isolated` is the supported local deploy path: it recreates **only** `chege-agent-local-web` on a private network (`chege-agent-local_chege-net`) and never touches unrelated containers. The script syncs `.env`, validates Compose, builds the app and sandbox images (`docker/sandbox.Dockerfile`), starts the stack on loopback, waits for `/healthz`, and prints all URLs.

```bash
bash scripts/deploy.sh --isolated         # supported local deploy: only chege-agent-local-web
bash scripts/deploy.sh --with-postgres    # internal Postgres 16, port 5432 NOT published
bash scripts/deploy.sh --with-ollama      # switch provider to host Ollama on :11434
bash scripts/deploy.sh --local-sandbox    # explicit local execution, no container isolation
bash scripts/deploy.sh --hard-reset       # tear down Chege containers first
bash scripts/deploy.sh doctor             # preflight checks only
bash scripts/deploy.sh status             # container status
bash scripts/deploy.sh logs chege-agent   # follow logs
bash scripts/deploy.sh stop               # stop, keep data
```

### Docker Resource Names

| Resource | Normal | Isolated (`--isolated`) |
|---|---|---|
| Compose project | `chege-agent` | `chege-agent-local` |
| Web/API container | `chege-agent-web` | `chege-agent-local-web` |
| Docker proxy container | `chege-agent-docker-proxy` | `chege-agent-local-docker-proxy` |
| Postgres container | `chege-agent-postgres` | `chege-agent-local-postgres` |
| Sandbox container | `chege-agent-sandbox-<slug>` | `chege-agent-local-sandbox-<slug>` |
| Network | `chege-agent_chege-net` | `chege-agent-local_chege-net` |
| App image | `chege-agent-web:0.3.1` | `chege-agent-web:0.3.1` |
| Sandbox image | `chege-agent-sandbox-polyglot:latest` | `chege-agent-sandbox-polyglot:latest` |
| Postgres volume | `chege-agent-postgres-data` | `chege-agent-local-postgres-data` |

For remote use, keep the loopback binding and tunnel in over SSH:

```bash
ssh -N -L 8000:127.0.0.1:8000 user@your-machine
```

---

## Safety Defaults, Dynamic Secrets & Configuration

- **Approvals:** Default `auto_edit` (ordinary file writes auto-run; destructive tools, non-allowlisted shell commands, and network/process tools require approval). Tool governance (disabled tools and `prompt_once` grants) always applies first—even in `full_auto`.
- **Automatic checkpoints:** Every run creates a Git checkpoint; revert stashes dirty work first.
- **Fail-loud sandboxing:** Docker mode uses `tcp://docker-socket-proxy:2375` (`--network none`, dropped caps, RO rootfs, PID/RAM/CPU caps) and fails loudly if the proxy is unreachable.

### How Demo Configs & Dynamic Secrets Work

Real credentials are **never committed** to Git:

| File | Tracked in Git? | Permissions | How Secrets Are Handled |
|---|---|---|---|
| [.env.example](.env.example) | Yes (demo template) | `0644` | Contains only safe placeholders (`POSTGRES_PASSWORD=change-me-generate-a-random-one`, commented `# CHEGE_*_API_KEY=...`). |
| `.env` | **No** (`.gitignore`d) | **`0600`** (enforced by `deploy.sh`) | Created automatically from `.env.example` during `scripts/deploy.sh`. When `--with-postgres` is used, `deploy.sh` dynamically generates a DSN-safe password in the format `<container_name>_YYYY_MM_DD_<16-char-random-hex>` (64-bit entropy) if unset or still the placeholder, and preserves existing custom passwords across redeploys. |
| `var/data/settings.json` | **No** (`.gitignore`d) | **`0600`** inside `0700` `var/data/` | Atomic JSON store for cloud LLM API keys saved via `/settings`. Takes precedence over `.env`; tokens are always masked in API responses and scrubbed from logs/SSE. |
| `var/data/mcp_servers.json` | **No** (`.gitignore`d) | **`0600`** | Stores external MCP server configs and optional auth headers/env vars (masked in API responses). |

> Do not expose this service to an untrusted network or public reverse proxy without adding your own authentication. See [docs/architecture/scaling-and-governance.md](docs/architecture/scaling-and-governance.md) for scaling and multi-tenant isolation guidance.

| Variable | Default | Purpose |
|---|---|---|
| `CHEGE_HOST` / `CHEGE_PORT` | `127.0.0.1` / `8000` | Loopback bind and host port. |
| `CHEGE_DATABASE_URL` | empty | Empty = SQLite (`./var/data/chege.db`); set automatically by `--with-postgres`. |
| `CHEGE_DEFAULT_CONTEXT_WINDOW` | `8192` | Agent-side prompt budget (separate from `CHEGE_LLAMACPP_CTX`). |
| `CHEGE_LLAMACPP_CTX` | `8192` | `llama-server` context (`n_ctx`); requires `bash scripts/llamacpp.sh restart`. |
| `CHEGE_SANDBOX_BACKEND` | `docker` | `docker` (isolated) or `local` (explicit no-isolation opt-in). |
| `CHEGE_DEFAULT_SANDBOX_IMAGE` | `chege-agent-sandbox-polyglot:latest` | Built from `docker/sandbox.Dockerfile` by `scripts/deploy.sh`. |
| `CHEGE_DEFAULT_PROVIDER` | `llama_cpp` | `llama_cpp`, `ollama`, or any of the 11 cloud provider IDs. |

Full environment variable, Settings console, and Model manager reference: [docs/user/configuration.md](docs/user/configuration.md).

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Cannot reach `llama.cpp` | Bound to loopback only | Start with `bash scripts/llamacpp.sh start` (binds `0.0.0.0:8080`). |
| Cannot reach Ollama | Host binding | `OLLAMA_HOST=0.0.0.0:11434 ollama serve`. |
| Port `8000` busy | Conflicting process | Set `CHEGE_PORT=8001` in `.env` and redeploy with `bash scripts/deploy.sh --isolated`. |
| Sandbox proxy unreachable | Docker daemon/proxy down | `bash scripts/deploy.sh logs docker-socket-proxy`. |
| Container unhealthy | Startup delay | `bash scripts/deploy.sh logs chege-agent`. |

More fixes: [docs/user/troubleshooting.md](docs/user/troubleshooting.md).

---

## Repository Files, Contributing & License

We love fellow coders jumping in! Whether you want to add a tool, improve the UI, test new local models, write docs, or fix edge-case bugs, please check out the standard repository files below:

| File / Directory | Purpose |
|---|---|
| [LICENSE](LICENSE) | **MIT License** — free to use, modify, and share. |
| [CONTRIBUTING.md](CONTRIBUTING.md) | How to set up locally, run tests, and open PRs/MRs against `dev`. |
| [SECURITY.md](SECURITY.md) | Deployment security boundary, supported versions (`0.3.x`), and vulnerability reporting. |
| [CHANGELOG.md](CHANGELOG.md) | Release history and unreleased changes. |
| [Makefile](Makefile) | Developer shortcuts (`make install`, `make test`, `make lint`, `make run`, `make deploy`). |
| [.env.example](.env.example) | Documented template for all environment variables (never commit `.env`). |
| [docs/README.md](docs/README.md) | Full engineering documentation (architecture, API contract, data model, threat model, runbooks). |

### Branching Model

- **`main`** — stable branch.
- **`dev`** — active staging & integration branch. Please branch off `dev` and open your Pull/Merge Request targeting `dev` (or from `dev` into `main` for releases).

Tests: `./py-env/bin/python -m pytest -q` (141 passed).
