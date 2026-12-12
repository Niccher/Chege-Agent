# Scaling, Privacy & Multi-Tenant Data Governance

Chege Agent is designed first as a **lightweight, personal / small-group (~1–20 users) hobby project**, while keeping clean architectural boundaries so it can scale cleanly via Docker to handle larger workloads and multi-user deployments.

This document separates **what ships today (`v0.3.1`)** from the **scaling, privacy, and multi-tenant governance blueprint** required when growing beyond a single local operator.

---

## 1. Current Shipping State (`v0.3.1`)

Today, Chege Agent runs as a **single-user, loopback-only (`127.0.0.1:8000`)** service with **no built-in authentication, user accounts, or tenant isolation**. Within that boundary, strong per-project data governance is already enforced in code:

| Control | Implementation in `v0.3.1` |
|---|---|
| **Workspace isolation** | Each project lives under `var/workdir/<slug>` with strict path canonicalization (`resolve_in` in `src/chege_agent/security/paths.py`) and symlink-escape rejection. |
| **Execution isolation** | Per-project Docker sandbox containers (`chege-agent-sandbox-<slug>`) run with `--network none`, UID `10001`, dropped capabilities, read-only rootfs, and CPU/RAM/PID caps via `tecnativa/docker-socket-proxy` (`NETWORKS=0`, `VOLUMES=0`). |
| **Database & pooling** | Embedded SQLite (WAL mode, `foreign_keys=ON`) by default; switches to internal PostgreSQL 16 (`--with-postgres`) with SQLAlchemy connection pooling (`pool_pre_ping=True`, `pool_size=5`, `max_overflow=10` in `src/chege_agent/db/database.py`). |
| **Secret protection** | `.env` is generated dynamically by `scripts/deploy.sh` (`chmod 600`); runtime cloud API keys live in `var/data/settings.json` (`0600` inside `0700` `var/data/`); MCP configs live in `var/data/mcp_servers.json` (`0600`); `src/chege_agent/security/scrubber.py` scrubs secrets from tool outputs, SSE events, and logs. |
| **Audit trails** | Every tool call (`tool_calls`), one-time grant (`tool_grants`), sandbox lifecycle event (`sandbox_events`), SSE event (`events`), and Git checkpoint is persisted and inspectable. |

---

## 2. Scaling via Docker

```mermaid
flowchart TB
    subgraph Tier1 ["Tier 1: Family / Small Group (1–20 Users — Vertical Docker Scaling)"]
        RP1["Reverse Proxy + TLS + Auth\n(Caddy / Nginx + Authelia)"]
        Web1["Single Larger chege-agent-web\n(Higher CPU/RAM limits + --with-postgres)"]
        PG1[("Internal PostgreSQL 16\n(chege-net, pool 5+10)")]
        GPU1["Dedicated GPU Host / Cloud APIs\n(llama-server / Ollama / Frontier)"]
        RP1 --> Web1
        Web1 --> PG1
        Web1 --> GPU1
    end

    subgraph Tier2 ["Tier 2: Larger Multi-Tenant Scale (20+ Users — Horizontal Docker Scaling)"]
        LB["Load Balancer + TLS + SSO\n(OIDC / JWT)"]
        W1["chege-agent-web Replica 1"]
        W2["chege-agent-web Replica N"]
        Redis[("Redis Pub/Sub\n(Cross-Replica SSE Fan-out)")]
        PG2[("Managed PostgreSQL + PgBouncer\n(Row-Level Security / RLS)")]
        Store[("Shared S3 / NFS Storage\n(Per-Tenant Workspaces & Uploads)")]
        SbxPool["Isolated Sandbox Workers\n(Per-Tenant Docker / gVisor / K8s)"]

        LB --> W1 & W2
        W1 & W2 --> Redis
        W1 & W2 --> PG2
        W1 & W2 --> Store
        W1 & W2 --> SbxPool
    end
```

### Tier 1 — Small Group / Family (~5–20 Users, Vertical Docker Scaling)

For a trusted household, family, or small dev lab sharing a single server:

1. **Switch from SQLite to PostgreSQL 16:** Deploy with `bash scripts/deploy.sh --with-postgres` to eliminate SQLite write-lock contention across concurrent sessions.
2. **Increase Docker container resources:** Give `chege-agent-web` and `postgres` explicit CPU and memory headroom via a Compose override (`deploy.resources.limits`), and run on a host with enough RAM/CPU for concurrent per-project sandbox containers.
3. **Add TLS + Access Control at the edge:** Keep `CHEGE_HOST=127.0.0.1` and place an authenticating reverse proxy (e.g., Caddy or Nginx paired with Authelia, Authentik, or OAuth2-Proxy) in front of `127.0.0.1:8000` so only authorized members can reach the UI.
4. **Scale inference separately:** Move `llama-server` or Ollama onto a dedicated GPU machine (with a larger 14B–32B+ model or higher concurrency slots) or configure cloud frontier API keys in `/settings`.

### Tier 2 — Larger Scale (20+ Users, Horizontal Docker Scaling)

Scaling beyond a single web container requires addressing **two stateful components** in the current single-node design:

1. **Cross-replica SSE Event Bus (`src/chege_agent/events/manager.py`):**
   - Today, `EventManager` persists monotonic `(run_id, seq)` rows in the database (safe across restarts), but live push delivery uses an in-memory `self._subscribers: dict[str, list[asyncio.Queue]]` per process.
   - To run `N` stateless `chege-agent-web` replicas behind a load balancer, replace the in-memory fan-out with **Redis Pub/Sub** (or PostgreSQL `LISTEN/NOTIFY`) so an SSE client connected to Replica B receives live events emitted by Replica A.
2. **Shared Workspace & Sandbox Placement:**
   - Replace local host bind mounts (`./var/workdir`) with shared network/object storage (NFS / CephFS / S3-synced ephemeral volumes) and route sandbox execution to dedicated sandbox hosts or a Kubernetes/gVisor/Kata pool so untrusted workloads never compete with the API tier.
3. **Database Connection Pooling:**
   - Place **PgBouncer** in front of managed PostgreSQL so `N` replicas × `(pool_size=5 + max_overflow=10)` never exhaust database connections.

---

## 3. Privacy at Scale

| Dimension | Local-Only Mode (`llama.cpp` / Ollama) | Cloud Frontier Mode (11 Cloud Providers) |
|---|---|---|
| **Code & prompt egress** | **Zero external egress** — prompts, diffs, and uploaded images/documents stay strictly on your host/LAN. | Prompts, tool outputs, and attached files are sent over HTTPS to the selected vendor API. |
| **Secret scrubbing** | `security/scrubber.py` redacts detected keys/tokens from tool outputs, SSE streams, and logs before storage or display. | Same scrubbing applies; additionally, avoid storing production secrets inside project workdirs sent to cloud models. |
| **Encryption in transit** | Loopback/SSH tunnel locally; **TLS 1.3** at reverse proxy for LAN/remote users. | HTTPS to vendor APIs + TLS 1.3 at reverse proxy for clients. |
| **Encryption at rest** | Host full-disk encryption (LUKS/FileVault) + `0600` secret files (`var/data/settings.json`, `.env`). | Same + managed encrypted DB volumes & KMS-encrypted per-tenant secret vaults at multi-tenant scale. |
| **Right to delete** | `DELETE /api/v1/projects/{slug}?confirm={slug}` cascades across sessions, messages, runs, events, tool records, checkpoints, and workspace files. | Same cascade deletion; review vendor API zero-data-retention (ZDR) policies for cloud calls. |

---

## 4. Multi-Tenant Data Governance Blueprint (Preventing Data Mixups)

> **Important:** Multi-tenant isolation is **not yet implemented in `v0.3.1`**. Do **not** expose a single instance to mutually untrusted users until the controls below are implemented and tested.

To guarantee that Tenant A can **never** read, modify, or leak Tenant B's data (preventing IDOR and cross-tenant mixups):

1. **Identity & Tenant Schema:**
   - Introduce `tenants` and `users` tables (backed by OIDC/SSO or hashed local auth with signed HttpOnly session cookies / short-lived JWTs).
   - Add a non-null `tenant_id` (and `owner_user_id`) foreign key to `projects`, `sessions`, `runs`, `notifications`, `sandbox_events`, and per-tenant `tool_settings`.
2. **Defense-in-Depth Query Scoping (App + Database):**
   - **Application layer:** Every FastAPI router extracts `current_tenant` from a verified auth dependency (`Depends(get_current_tenant)`) and scopes **every** `SELECT`/`UPDATE`/`DELETE` with `.where(Model.tenant_id == current_tenant.id)`. Returning `404` (not `403`) on cross-tenant IDs prevents resource enumeration.
   - **Database layer (PostgreSQL RLS):** Enable PostgreSQL **Row-Level Security (`ENABLE ROW LEVEL SECURITY`)** with `SET LOCAL app.current_tenant_id = :tid` per transaction so even a missed `WHERE` clause in application code cannot leak rows across tenants.
3. **Filesystem & Sandbox Isolation:**
   - Partition workspace roots by tenant: `var/workdir/<tenant_id>/<project_slug>`, enforcing `resolve_in` against the tenant-scoped root.
   - Prefix sandbox containers and derived images with `<tenant_id>` (`chege-sandbox-<tenant_id>-<slug>`) and enforce per-tenant CPU/RAM/disk quotas.
4. **Per-Tenant Secret Vault:**
   - Replace the single shared `var/data/settings.json` and `var/data/mcp_servers.json` with a database-backed, envelope-encrypted (`AES-256-GCM` / KMS) `tenant_secrets` table so one user's cloud API keys or MCP tokens are never visible to or billed by another user.
5. **Cross-Tenant Regression Tests:**
   - Gate every release with automated IDOR tests asserting that Tenant B receives `404` when attempting to read/write/stream/delete Tenant A's projects, sessions, runs, files, SSE streams, or notifications.
