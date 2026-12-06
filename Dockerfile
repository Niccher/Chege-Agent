FROM python:3.12-slim

# Install git, ripgrep (for ultra-fast code grep), and curl (for healthchecks)
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    ripgrep \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install pinned Python dependencies
COPY requirements.txt pyproject.toml ./
RUN pip install --no-cache-dir -r requirements.txt

# Copy source code (includes bundled webui/)
COPY src/ ./src/
ENV PYTHONPATH=/app/src

ARG GIT_COMMIT=unknown
ARG GIT_COMMIT_TIME=
ARG BUILD_TIME=
ENV CHEGE_GIT_COMMIT=${GIT_COMMIT} \
    CHEGE_GIT_COMMIT_TIME=${GIT_COMMIT_TIME} \
    CHEGE_BUILD_TIME=${BUILD_TIME}

# Create unprivileged user (SEC-04, ENG-04)
RUN useradd -u 10001 -m -s /bin/bash chege && \
    mkdir -p /app/data /app/workdir /app/logs && \
    chown -R chege:chege /app

USER chege

# Expose API port (Standard ASGI/FastAPI port)
EXPOSE 8000

# Healthcheck probe (ENG-07)
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD curl -f http://127.0.0.1:8000/healthz || exit 1

# Production startup command (without insecure --reload)
CMD ["uvicorn", "chege_agent.main:app", "--host", "0.0.0.0", "--port", "8000"]
