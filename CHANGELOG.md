# Changelog

All notable changes to Chege Agent are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Chat Image Upload / Clipboard Paste (`Ctrl+V`) & `inspect_image` Vision Tool:**
  - Added `POST /api/v1/files/upload` (saves validated PNG/JPEG/WEBP/GIF images up to 10 MB under `.chege/uploads/`) and `GET /api/v1/files/media` for persistent chat thumbnail rendering, backed by `messages.media_json` (auto-migrated in `init_db()` and preserved on fork).
  - Added Playground attach button (`#attach-image-btn`), `Ctrl+V` clipboard screenshot paste, pending attachment preview chips, and clickable chat thumbnails.
  - Added native multimodal image forwarding for vision-capable models (`OllamaProvider`, `OpenAICompatProvider` / `LlamaCppProvider`) and a read-only `inspect_image` tool so text-only coding models (`qwen2.5-coder:7b`, `qwen3:8b`) can delegate workspace/attached images to an installed local vision model (`qwen2.5vl:3b` / `qwen2.5vl:7b`).
- **Curated Ollama & GGUF Coding/Vision Model Catalog (`/models`):**
  - Added a one-click **Recommended Ollama Coding & Vision Models** pull list (`qwen3:8b`, `qwen2.5-coder:7b`, `granite3.2:8b`, `qwen3:4b`, `llama3.1:8b`, `qwen2.5vl:3b`, `qwen2.5vl:7b`) and `Qwen3 8B` / `Qwen3 4B` GGUFs to `model_catalog.py`, plus an **Ollama vs. llama.cpp** comparison section on `/models`.
- **Unique Chat URLs (`/app/c/<session_id>` and `/app/p/<project_slug>`):** Bookmarkable, refresh-safe chat deep links with `history.pushState`/`popstate` Back/Forward navigation, `localStorage` last-chat fallback, a copy-link button in the Playground header, and `project_slug`/`project_name` returned by `GET /api/v1/sessions/{session_id}`.
- **Thinking-Loop Evasion (`ThinkingLoopGuard` + `Think` Toggle):**
  - Real-time `ThinkingLoopGuard` in `loop_guard.py` / `run_manager.py` detects repeated thoughts, hesitation spirals (`"Wait, ... Let me check ... So the next step ..."`), and runaway char/time budgets (12,000 chars / 120s) on streamed reasoning, interrupting the loop and retrying concisely with `ollama_think=False` (and `/no_think` for Qwen3 on `llama.cpp`).
  - Automatic Qwen3/QwQ-safe thinking sampling (`temperature >= 0.6`, `top_p >= 0.95`, `top_k = 20`, `repeat_penalty >= 1.15`) to prevent greedy/low-temperature repetition loops.
  - Per-run `think` override (`POST /api/v1/runs`, preserved across approval pauses and `ask_user` replies) exposed via a `Think: Auto / On / Off` selector in the Playground composer bar, plus a concise-reasoning guideline in the system prompt.

### Changed
- **Unified Collapsible & Persistent `AGENT` Tool Cards:** Live and reloaded tool calls now render identically inside a single chronological `AGENT` bubble using collapsible `<details class="tool-card">` cards with warm styling, inline argument previews, full persisted `tool_calls_json` argument pairing, auto-collapse on success, and auto-expand on errors.
- **Chronological Reasoning Placement & Timer Display:** Per-step `REASONING` accordions now render inside the `AGENT` bubble in strict chronological order alongside tool calls, displaying `Thinking X.Xs…` while streaming, `Thought for X.Xs` when persisted with a duration, and `Thought` for older rows without a stored duration.

### Fixed
- Fixed `_parse_text_tool_calls()` in `run_manager.py` to extract leading raw JSON tool calls even when local models (e.g. `qwen2.5-coder:7b` on Ollama) append explanatory prose after the JSON object.
- Renamed the sidebar `Notifications` nav item to `Alerts` with `text-nowrap` so it stays on a single line.
- Recorded accurate non-zero `thinking_ms` on all thinking-bearing assistant messages (advancing `thinking_ended` when content/tool calls begin or stream finishes) and preserved `thinking_ms` when forking a session (`POST /api/v1/sessions/{id}/fork`).
- Eliminated double `loadSession` fetches and duplicate browser history entries when creating or forking threads.

## [0.3.1] - 2026-12-06

### Fixed
- Fixed `streamable_http` MCP transport in `MCPManager` (`streamable_http_client` SDK import and passing custom headers via `httpx.AsyncClient`).
- Fixed symlink escape in `skill_tools.py` by validating `path.resolve().is_relative_to(resolved_base)` on target `SKILL.md` / `*.md` files.
- Fixed `DynamicMCPTool` rejecting JSON Schema `"number"` (float) parameters.
- Preserved Auto-Verify modified-file tracking (`_modified_runs`) across `continue_run()` approval resumes.
- Deferred mixed `ask_user` calls cleanly when a turn also contains approval-gated tool calls so no `tool_call_id` is orphaned.
- Added `<tool_call>` text-protocol fallback parsing to `spawn_subagent` for local `llama.cpp` models.
- Reported Python `SyntaxError` with line numbers directly in `file_outline`.

## [0.3.0] - 2026-12-06

### Added
- **Wave 1 — Full MCP Client & Interactive UI:**
  - `MCPManager` (`stdio`, `sse`, `streamable_http` transports), atomic `0600` config persistence (`var/data/mcp_servers.json`), secret masking, SSRF metadata checks, and dynamic `mcp__<server>__<tool>` registration with secret scrubbing.
  - `/api/v1/mcp` endpoints (`GET`, `POST`, `POST /{name}/reload`, `DELETE /{name}`) and **External MCP servers** panel on `/tools`.
  - Playground UI wired to `POST /api/v1/runs/{run_id}/reply` (live `ask_user` replies) and per-project `ApprovalPolicy` (`Default | Allow | Ask | Deny`) controls in the Tools tab.
- **Wave 2 — Context Intelligence:**
  - AST & polyglot symbol navigation tools: `file_outline` and `find_symbol` (Python `ast` + JS/TS/Go/Rust/JVM/C extractors).
  - Reusable project & global skills (`.chege/skills/` and `var/data/skills/`) with lean 1-line prompt index and on-demand `read_skill` tool.
  - Auto-Compaction (context summarization at ~75% prompt budget) with tool-pair boundary safety, deterministic fallback, and `Session.summary_text` persistence.
- **Wave 3 — Autonomous Engineering:**
  - Read-only research subagent tool (`spawn_subagent`) with isolated context, strict READ-only allowlist, recursion prevention, step/time caps, and secret scrubbing.
  - Per-project Auto-Verify loop (`PUT /api/v1/projects/{slug}/settings` + Playground Actions UI) that runs `verify_command` in the sandbox after file edits and feeds failures back until passing or retry cap.

## [0.2.1] - 2026-12-06

### Added
- Interactive `ask_user` run pausing (`awaiting_input`) and `POST /api/v1/runs/{run_id}/reply` endpoint with strict state checks, 16 KB length cap, NUL-byte rejection, secret scrubbing, and `llm_call_id` preservation.
- Per-project `ApprovalPolicy` enforcement in `ApprovalEngine` (strictly subordinate to global tool disable and `prompt_once` grant governance) plus `GET/PUT/DELETE /api/v1/projects/{slug}/policies` endpoints.
- Standard open-source repository files (`LICENSE` MIT, `CHANGELOG.md`, `SECURITY.md`, `CONTRIBUTING.md`, `.editorconfig`, `.gitattributes`, `.github/ISSUE_TEMPLATE/`, `PULL_REQUEST_TEMPLATE.md`, `Makefile`).
- 4 new regression tests covering `ask_user` pause/reply, `ApprovalPolicy` precedence & CRUD API, `var/data` `0700` auto-creation, and `.dockerignore` vendor asset inclusion.

### Changed
- Restructured codebase to the standard PyPA `src/chege_agent/` package layout with unified `api/v1/` routers and bundled `webui/` assets.
- Consolidated persistent runtime directories under `var/` (`var/data` with `0700` mode, `var/logs`, `var/workdir`, auto-created on startup).
- Organized Docker compose overlays and sandbox image under `docker/`.
- Synced stale path references across `docs/` and `README.md`.

### Fixed
- Fixed critical `.dockerignore`/`.gitignore` bare `vendor/` pattern that excluded `src/chege_agent/webui/assets/vendor/` from Docker build contexts.
- Removed legacy `migrate_v1_logs.py`, empty `fast-api/`, and empty `data/secrets/`.

## [0.2.0] - 2026-12-06

### Added
- Standalone CLI entrypoint (`chege-agent serve`, `chege-agent logs`, `chege-agent --version`) and PyInstaller single-binary spec (`packaging/chege-agent.spec`).
- Single-source version module (`version.py`) and `_MEIPASS` bundled-asset support.
- `CHEGE_HOST_WORKDIR` support for sibling Docker sandbox bind mounts and `docker_host="env"` (`docker.from_env()`) support for native CLI runs.
- Automatic schema column migrations in `init_db()` for `runs.policy_mode` and `tool_calls.llm_call_id`.
- Centralized secret scrubbing across `EventManager`, `ReadFileTool`, `GrepTool`, `OpenAICompatProvider`, and `structlog`, covering Gemini, Groq, xAI, Hugging Face, Perplexity, URI credentials, and `.env` assignments.
- Live DB connectivity check (`SELECT 1`) in `/readyz`.
- 11 new regression tests covering sandbox container creation, non-destructive Git checkpoints/revert, secret scrubbing, context truncation, local sandbox env isolation, and CLI commands.

### Fixed
- Fixed `DockerSandbox._find_or_create_container()` passing invalid `client.utils.create_host_config` / `host_config=` kwargs to `docker-py`.
- Fixed `CheckpointManager.revert_run()` failing with `git reset --hard -- <sha>` and made `create_checkpoint()` non-destructive using a temporary `GIT_INDEX_FILE`.
- Fixed `RunManager` reusing a closed SQLAlchemy `Session` across agent steps, preserving `llm_call_id`, `model`, and `policy_mode` across approval resumes, and handling mixed safe + gated tool calls.
- Fixed `scripts/modelctl.py` `curl` stderr pipe deadlock, `.curlrc` permission race, and redirect SSRF bypass by switching to Python `urllib` streaming with per-hop redirect validation.
- Fixed `0600` TOCTOU permission race and concurrent write race in `Settings.save_settings()`.
- Sanitized child process environment and added process-group timeout cleanup in `LocalSandbox`.
- Aligned canonical default port (`8000`) and `CHEGE_LLAMACPP_CTX` (`8192`) across code, scripts, WebUI, and documentation.
