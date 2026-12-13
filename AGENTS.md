# Chege Agent — Agent Ground Truth

## Stack & Layout
- **Role:** Modular Python AI agent service (Python >= 3.11, FastAPI, Uvicorn, Ollama, Pydantic, Psycopg, Docker).
- **Layout:** `src/` (application package), `tests/` (pytest suite), `docker/`, `packaging/`, `scripts/` (`deploy.sh`, `llamacpp.sh`, `modelctl.py`).

## System Boundaries
- **Core Services (`docker-compose.yml`):** `chege-agent`, `docker-socket-proxy` on internal network `chege-net`.
- **LLM Runtime:** Connects to configured local/remote Ollama or `llama.cpp` endpoints via environment config; never hardcode host IPs or tokens.

## Verification Commands (Run Before Finishing)
- **Lint & Format:** `ruff check .`
- **Typecheck:** `mypy src`
- **Tests:** `pytest`
- **Compose:** `docker compose config --quiet`

## Repo-Specific Constraints
- Keep all tool schemas and API payloads strictly typed with Pydantic.
- Mock external LLM/Ollama calls in unit tests so CI runs offline and deterministically.
- Never commit `py-env/`, `var/`, `.env`, or model weights.
