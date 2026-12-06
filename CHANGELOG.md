# Changelog

All notable changes to Chege Agent are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
