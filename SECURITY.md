# Security Policy

## Deployment Boundary

Chege Agent is designed as a **personal, local-only, single-user** coding agent:

- **No built-in authentication:** Bind exclusively to `127.0.0.1` (`CHEGE_HOST=127.0.0.1`). Do not expose the HTTP port directly to a LAN or public network without placing your own authenticating reverse proxy or SSH tunnel in front of it.
- **Sandboxed code execution:** The default Docker sandbox runs per-project containers with `--network none`, `cap_drop=ALL`, read-only root filesystem, and CPU/RAM/PID caps. `--sandbox local` / `--local-sandbox` is an explicit opt-in without container isolation.
- **Secrets handling:** API keys persisted via Settings are stored in `var/data/settings.json` with `0600` permissions and masked in API responses. Secret scrubbing is applied to tool outputs, events, and logs.

## Supported Versions

| Version | Supported |
| --- | --- |
| `0.3.x` | Yes |
| `< 0.3.0` | No |

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, report vulnerabilities privately via GitHub Security Advisories on the repository (**Security → Advisories → Report a vulnerability**) with:
1. A clear description of the issue and affected files/endpoints.
2. Reproduction steps or a minimal proof of concept.
3. Suggested impact and remediation if known.

We aim to acknowledge reports within 72 hours and provide a fix or mitigation plan as quickly as possible.
