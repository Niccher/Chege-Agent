import asyncio
import io
import json
import re
import shlex
import time
from pathlib import Path
from typing import Any, AsyncIterator

from sqlmodel import Session

from chege_agent.core.logging import get_logger
from chege_agent.sandbox.base import BaseSandbox, ProcessInfo
from chege_agent.security.paths import resolve_in

logger = get_logger("sandbox.docker")

SANDBOX_BASE_IMAGE_PRESETS: list[dict[str, str]] = [
    {
        "image": "chege-agent-sandbox-polyglot:latest",
        "label": "Debian 13 + Python 3.12 (Default)",
        "distro": "debian",
        "manager": "apt",
    },
    {
        "image": "fedora:41",
        "label": "Fedora 41 (RPM / dnf)",
        "distro": "fedora",
        "manager": "dnf",
    },
    {
        "image": "rockylinux:9-minimal",
        "label": "Rocky Linux 9 Minimal (Enterprise RPM / microdnf)",
        "distro": "rocky",
        "manager": "dnf",
    },
    {
        "image": "alpine:3.21",
        "label": "Alpine 3.21 (Lightweight / apk)",
        "distro": "alpine",
        "manager": "apk",
    },
]

_ALLOWED_BASE_IMAGE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}$")
_PROJECT_INSTALL_LOCKS: dict[str, asyncio.Lock] = {}
_PROJECT_LAST_USED: dict[str, float] = {}


def get_project_install_lock(project_slug: str) -> asyncio.Lock:
    """Return a per-project asyncio.Lock serializing sandbox image builds."""
    lock = _PROJECT_INSTALL_LOCKS.get(project_slug)
    if lock is None:
        lock = asyncio.Lock()
        _PROJECT_INSTALL_LOCKS[project_slug] = lock
    return lock


def touch_project_sandbox(project_slug: str) -> None:
    _PROJECT_LAST_USED[project_slug] = time.monotonic()


def get_project_last_used(project_slug: str) -> float | None:
    return _PROJECT_LAST_USED.get(project_slug)


def validate_base_image_name(image: str) -> str:
    cleaned = (image or "").strip()
    if not cleaned or not _ALLOWED_BASE_IMAGE_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid sandbox base image name: {image!r}")
    return cleaned


def record_sandbox_event(
    *,
    project_slug: str,
    action: str,
    container_name: str = "",
    image_tag: str = "",
    base_image: str = "",
    manager: str | None = None,
    packages: list[str] | None = None,
    status: str = "ok",
    duration_ms: int = 0,
    details: str = "",
    session_id: str | None = None,
    run_id: str | None = None,
) -> None:
    """Persist a SandboxEvent row to SQLite (best-effort, never crashes sandbox calls)."""
    try:
        from chege_agent.db.database import get_db_engine
        from chege_agent.db.models import SandboxEvent

        engine = get_db_engine()
        with Session(engine) as db:
            ev = SandboxEvent(
                project_slug=project_slug,
                session_id=session_id,
                run_id=run_id,
                action=action,
                container_name=container_name,
                image_tag=image_tag,
                base_image=base_image,
                manager=manager,
                packages_json=json.dumps(packages) if packages else None,
                status=status,
                duration_ms=max(0, int(duration_ms)),
                details=(details or "")[:2000],
            )
            db.add(ev)
            db.commit()
    except Exception as exc:
        logger.debug(f"Skipping SandboxEvent persistence ({action}): {exc}")


class DockerSandboxError(RuntimeError):
    """Raised when the configured Docker sandbox cannot be used."""


class DockerSandbox(BaseSandbox):
    """
    Per-project container sandbox reached through the restricted Docker API
    proxy (SBX-01).

    There is deliberately no silent fallback to local execution: if the proxy
    or sandbox image is unavailable, the run fails loudly. Use
    ``CHEGE_SANDBOX_BACKEND=local`` explicitly when isolation is not wanted.
    """

    def __init__(
        self,
        workspace_root: Path,
        project_slug: str,
        image: str = "chege-agent-sandbox-polyglot:latest",
        docker_host: str = "tcp://docker-socket-proxy:2375",
        container_prefix: str = "chege-agent-sandbox",
        host_workspace_root: Path | None = None,
    ):
        self.workspace_root = workspace_root.resolve()
        self.host_workspace_root = (
            host_workspace_root.resolve() if host_workspace_root is not None else self.workspace_root
        )
        self.project_slug = project_slug
        self.image = image
        self.docker_host = docker_host
        self.container_prefix = container_prefix
        self.container_name = f"{container_prefix}-{project_slug}"
        self._client: Any = None
        self._processes: dict[str, dict[str, Any]] = {}
        self._session_id: str | None = None
        self._run_id: str | None = None

    def set_context(self, *, session_id: str | None = None, run_id: str | None = None) -> None:
        self._session_id = session_id
        self._run_id = run_id

    # -- client / container lifecycle -------------------------------------

    def _get_client(self):
        if self._client is not None:
            return self._client

        try:
            import docker
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise DockerSandboxError(
                "Docker sandbox requires the 'docker' Python package. "
                "Install requirements.txt or use CHEGE_SANDBOX_BACKEND=local."
            ) from exc

        try:
            if not self.docker_host or self.docker_host == "env":
                client = docker.from_env(timeout=30)
            else:
                client = docker.DockerClient(base_url=self.docker_host, timeout=30)
            client.ping()
        except Exception as exc:
            raise DockerSandboxError(
                f"Cannot reach the Docker sandbox daemon ({self.docker_host}): {exc}"
            ) from exc

        self._client = client
        logger.info(f"Connected to Docker sandbox proxy {self.docker_host}.")
        return client

    def _workdir(self, cwd: str) -> str:
        relative = resolve_in(self.workspace_root, cwd).relative_to(self.workspace_root).as_posix()
        return "/workspace" if relative == "." else f"/workspace/{relative}"

    def _project_image_tag(self) -> str:
        safe_slug = re.sub(r"[^a-z0-9_.-]+", "-", self.project_slug.lower()).strip("-") or "default"
        return f"{self.container_prefix}-img-{safe_slug}:latest"

    def _effective_image(self, client) -> str:
        from docker.errors import ImageNotFound

        project_tag = self._project_image_tag()
        try:
            client.images.get(project_tag)
            return project_tag
        except ImageNotFound:
            return self.image
        except Exception:
            return self.image

    def _ensure_bootstrapped_image(self, client) -> str:
        """Ensure a usable project image exists.

        For the default Debian polyglot image, use it directly until packages are
        installed. For non-default upstream base images (e.g. fedora:41,
        rockylinux:9, alpine:3.21), build a one-time bootstrap layer that ensures
        `bash`, `ca-certificates`, `git`, UID `10001:10001` (`chege`), and
        `/workspace` exist so all hardening flags work across distros.
        """
        from docker.errors import BuildError, ImageNotFound

        project_tag = self._project_image_tag()
        try:
            existing_img = client.images.get(project_tag)
            labels = getattr(existing_img, "labels", None) or {}
            recorded_base = (labels.get("chege.base_image") or "").strip()
            if not recorded_base or recorded_base == self.image:
                return project_tag
            logger.info(
                f"Base image changed for {self.project_slug} ({recorded_base} -> {self.image}); rebuilding {project_tag}"
            )
        except ImageNotFound:
            pass
        except Exception:
            return self.image

        if self.image == "chege-agent-sandbox-polyglot:latest":
            return self.image

        t0 = time.monotonic()
        bootstrap_cmd = (
            "if command -v apt-get >/dev/null 2>&1; then "
            "apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends bash ca-certificates git && rm -rf /var/lib/apt/lists/*; "
            "elif command -v dnf >/dev/null 2>&1; then "
            "dnf install -y bash ca-certificates git shadow-utils && dnf clean all; "
            "elif command -v microdnf >/dev/null 2>&1; then "
            "microdnf install -y bash ca-certificates git shadow-utils && microdnf clean all; "
            "elif command -v yum >/dev/null 2>&1; then "
            "yum install -y bash ca-certificates git shadow-utils && yum clean all; "
            "elif command -v apk >/dev/null 2>&1; then "
            "apk add --no-cache bash ca-certificates git; "
            "fi && "
            "(id -u 10001 >/dev/null 2>&1 || "
            "(command -v useradd >/dev/null 2>&1 && useradd -u 10001 -m -s /bin/bash chege) || "
            "(addgroup -g 10001 chege 2>/dev/null || true; adduser -D -u 10001 -G chege -s /bin/bash chege)) && "
            "mkdir -p /workspace /tmp && chown -R 10001:10001 /workspace /tmp"
        )
        dockerfile = (
            f"FROM {self.image}\n"
            f'LABEL chege.base_image="{self.image}"\n'
            f"USER root\n"
            f"RUN {bootstrap_cmd}\n"
            f"USER 10001:10001\n"
            f"WORKDIR /workspace\n"
            f'CMD ["sleep", "infinity"]\n'
        )
        logger.info(f"Bootstrapping non-default sandbox base image {self.image} -> {project_tag}")
        try:
            client.images.build(
                fileobj=io.BytesIO(dockerfile.encode("utf-8")),
                tag=project_tag,
                rm=True,
                forcerm=True,
                timeout=300,
            )
            record_sandbox_event(
                project_slug=self.project_slug,
                action="image.bootstrapped",
                container_name=self.container_name,
                image_tag=project_tag,
                base_image=self.image,
                status="ok",
                duration_ms=int((time.monotonic() - t0) * 1000),
                details=f"Bootstrapped {self.image} with bash, git, and UID 10001",
                session_id=self._session_id,
                run_id=self._run_id,
            )
            return project_tag
        except (BuildError, Exception) as exc:
            record_sandbox_event(
                project_slug=self.project_slug,
                action="image.bootstrapped",
                container_name=self.container_name,
                image_tag=project_tag,
                base_image=self.image,
                status="error",
                duration_ms=int((time.monotonic() - t0) * 1000),
                details=str(exc),
                session_id=self._session_id,
                run_id=self._run_id,
            )
            raise DockerSandboxError(
                f"Failed to bootstrap sandbox base image '{self.image}': {exc}"
            ) from exc

    def _find_or_create_container(self, client):
        from docker.errors import NotFound

        touch_project_sandbox(self.project_slug)
        created_now = False
        target_image = self._effective_image(client)
        try:
            container = client.containers.get(self.container_name)
        except NotFound:
            t0 = time.monotonic()
            target_image = self._ensure_bootstrapped_image(client)
            logger.info(f"Creating sandbox container {self.container_name} from {target_image}.")
            # Security Rationale & Hardening Policy:
            # 1. network_mode="none": Enforces absolute network isolation. Agent tools cannot exfiltrate data,
            #    pivot to local network services, or initiate outbound reverse shells.
            # 2. cap_drop=["ALL"]: Strips all Linux POSIX capabilities (chown, setuid, sys_admin, net_raw, etc.),
            #    minimizing kernel attack surface and preventing container escapes.
            # 3. read_only=True: Root filesystem is immutable; untrusted processes cannot modify system binaries,
            #    install persistent backdoors, or tamper with system libraries.
            # 4. tmpfs with noexec,nosuid: Allows temporary file scratchpads in memory without allowing binary execution
            #    or setuid escalation from /tmp.
            # 5. mem_limit, nano_cpus, pids_limit: Thwarts fork-bombs and runaway resource exhaustion on the host.
            try:
                container = client.containers.create(
                    image=target_image,
                    name=self.container_name,
                    command="sleep infinity",
                    working_dir="/workspace",
                    user="10001:10001",
                    environment={"HOME": "/tmp", "PYTHONDONTWRITEBYTECODE": "1"},
                    volumes={str(self.host_workspace_root): {"bind": "/workspace", "mode": "rw"}},
                    network_mode="none",
                    mem_limit="2g",
                    nano_cpus=2_000_000_000,
                    pids_limit=128,
                    cap_drop=["ALL"],
                    read_only=True,
                    tmpfs={"/tmp": "rw,noexec,nosuid,size=128m"},
                    detach=True,
                )
                created_now = True
                record_sandbox_event(
                    project_slug=self.project_slug,
                    action="container.created",
                    container_name=self.container_name,
                    image_tag=target_image,
                    base_image=self.image,
                    status="ok",
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    details=f"Created hardened container from {target_image}",
                    session_id=self._session_id,
                    run_id=self._run_id,
                )
            except Exception as exc:
                record_sandbox_event(
                    project_slug=self.project_slug,
                    action="container.created",
                    container_name=self.container_name,
                    image_tag=target_image,
                    base_image=self.image,
                    status="error",
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    details=str(exc),
                    session_id=self._session_id,
                    run_id=self._run_id,
                )
                raise DockerSandboxError(
                    f"Could not create sandbox container from '{target_image}'. "
                    f"Build it with: docker build -f docker/sandbox.Dockerfile -t {self.image} docker. "
                    f"Original error: {exc}"
                ) from exc

        if container.status != "running":
            t_start = time.monotonic()
            try:
                container.start()
                if not created_now:
                    record_sandbox_event(
                        project_slug=self.project_slug,
                        action="container.started",
                        container_name=self.container_name,
                        image_tag=target_image,
                        base_image=self.image,
                        status="ok",
                        duration_ms=int((time.monotonic() - t_start) * 1000),
                        details="Started existing sandbox container",
                        session_id=self._session_id,
                        run_id=self._run_id,
                    )
            except Exception as exc:
                raise DockerSandboxError(f"Could not start sandbox container: {exc}") from exc

        return container

    async def _ensure_container(self):
        client = await asyncio.to_thread(self._get_client)
        return await asyncio.to_thread(self._find_or_create_container, client)

    @staticmethod
    def _decode(value: bytes | str | None) -> str:
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return str(value)

    # -- BaseSandbox implementation ---------------------------------------

    async def execute(
        self,
        command: str,
        cwd: str = ".",
        env: dict[str, str] | None = None,
        timeout: int = 60,
    ) -> tuple[int, str, str]:
        container = await self._ensure_container()
        workdir = self._workdir(cwd)

        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    container.exec_run,
                    ["bash", "-lc", command],
                    workdir=workdir,
                    environment=env,
                    demux=True,
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            return (-1, "", f"Command timed out after {timeout} seconds.")

        exit_code, output = result
        stdout, stderr = output if isinstance(output, tuple) else (output, None)
        return (exit_code or 0, self._decode(stdout), self._decode(stderr))

    async def execute_stream(
        self,
        command: str,
        cwd: str = ".",
        env: dict[str, str] | None = None,
        timeout: int = 60,
    ) -> AsyncIterator[str]:
        container = await self._ensure_container()
        workdir = self._workdir(cwd)

        result = await asyncio.to_thread(
            container.exec_run,
            ["bash", "-lc", command],
            workdir=workdir,
            environment=env,
            stream=True,
            demux=False,
        )
        # docker-py returns (exec_id, stream) when stream=True; tolerate a bare
        # generator too so this keeps working across SDK versions.
        output = result[1] if isinstance(result, tuple) else result

        buffer = ""
        while True:
            try:
                chunk = await asyncio.wait_for(
                    asyncio.to_thread(next, output, None),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                yield f"[ERROR]: Command timed out after {timeout} seconds."
                return

            if chunk is None:
                break
            buffer += self._decode(chunk)
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                yield line.rstrip("\r")
        if buffer.strip():
            yield buffer.rstrip("\r")

    async def start_process(self, command: str, name: str, cwd: str = ".") -> str:
        await self._ensure_container()
        process_id = f"sbx-{name[:24]}-{len(self._processes) + 1}"
        log_path = f"/tmp/chege-{process_id}.log"
        shell = f"nohup bash -lc {shlex.quote(command)} > {log_path} 2>&1 & echo $!"

        exit_code, stdout, stderr = await self.execute(shell, cwd=cwd, timeout=15)
        if exit_code != 0:
            raise DockerSandboxError(f"Could not start background process: {stderr or stdout}")

        pid = stdout.strip().splitlines()[-1] if stdout.strip() else ""
        self._processes[process_id] = {
            "id": process_id,
            "name": name,
            "command": command,
            "pid": pid,
            "log": log_path,
        }
        logger.info(f"Started sandbox process {process_id} (pid {pid}).")
        return process_id

    async def read_process_output(self, process_id: str, since_line: int = 0) -> list[str]:
        process = self._processes.get(process_id)
        if not process:
            return []
        start = max(1, since_line + 1)
        code, stdout, _ = await self.execute(
            f"tail -n +{start} {shlex.quote(process['log'])} 2>/dev/null || true",
            timeout=15,
        )
        return stdout.splitlines() if code == 0 else []

    async def kill_process(self, process_id: str) -> bool:
        process = self._processes.get(process_id)
        if not process:
            return False
        pid_str = shlex.quote(str(process["pid"]))
        code, _, _ = await self.execute(
            f"kill {pid_str} 2>/dev/null",
            timeout=15,
        )
        if code == 0:
            self._processes.pop(process_id, None)
            return True
        check_code, _, _ = await self.execute(
            f"kill -0 {pid_str} 2>/dev/null",
            timeout=10,
        )
        if check_code != 0:
            self._processes.pop(process_id, None)
            return True
        return False

    async def list_processes(self) -> list[ProcessInfo]:
        result: list[ProcessInfo] = []
        for process in self._processes.values():
            code, _, _ = await self.execute(
                f"kill -0 {shlex.quote(str(process['pid']))} 2>/dev/null",
                timeout=10,
            )
            try:
                pid = int(process["pid"])
            except (TypeError, ValueError):
                pid = None
            result.append(
                ProcessInfo(
                    id=process["id"],
                    name=process["name"],
                    command=process["command"],
                    status="running" if code == 0 else "stopped",
                    pid=pid,
                )
            )
        return result

    async def install_packages(
        self,
        manager: str,
        packages: list[str],
        timeout: int = 300,
    ) -> tuple[int, str, str]:
        """Install packages into a per-project derived Docker image and recreate the hardened container.

        Serialized per-project via asyncio.Lock so concurrent installs never race
        or overwrite each other's image layers. Supports apt, dnf, apk, pip, npm,
        and auto (detects the container's native OS package manager).
        """
        mgr = (manager or "auto").strip().lower()
        if mgr not in ("auto", "apt", "dnf", "apk", "pip", "npm"):
            return (1, "", f"Unsupported package manager '{manager}'. Allowed: auto, apt, dnf, apk, pip, npm.")
        if not packages:
            return (1, "", "No packages specified.")

        quoted = " ".join(shlex.quote(p) for p in packages)
        if mgr == "auto":
            run_line = (
                "RUN if command -v apt-get >/dev/null 2>&1; then "
                f"apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends {quoted} && rm -rf /var/lib/apt/lists/*; "
                "elif command -v dnf >/dev/null 2>&1; then "
                f"dnf install -y {quoted} && dnf clean all; "
                "elif command -v microdnf >/dev/null 2>&1; then "
                f"microdnf install -y {quoted} && microdnf clean all; "
                "elif command -v yum >/dev/null 2>&1; then "
                f"yum install -y {quoted} && yum clean all; "
                "elif command -v apk >/dev/null 2>&1; then "
                f"apk add --no-cache {quoted}; "
                "else echo 'No supported OS package manager found' >&2; exit 1; fi"
            )
        elif mgr == "apt":
            run_line = (
                f"RUN apt-get update && "
                f"DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends {quoted} && "
                f"rm -rf /var/lib/apt/lists/*"
            )
        elif mgr == "dnf":
            run_line = (
                f"RUN (dnf install -y {quoted} || microdnf install -y {quoted} || yum install -y {quoted}) && "
                f"(dnf clean all || microdnf clean all || yum clean all || true)"
            )
        elif mgr == "apk":
            run_line = f"RUN apk add --no-cache {quoted}"
        elif mgr == "pip":
            run_line = f"RUN pip install --no-cache-dir {quoted}"
        else:
            run_line = f"RUN npm install -g {quoted}"

        def _build_and_recreate() -> tuple[int, str, str]:
            from docker.errors import BuildError, NotFound

            t0 = time.monotonic()
            client = self._get_client()
            base_image = self._ensure_bootstrapped_image(client)
            target_tag = self._project_image_tag()
            dockerfile = f'FROM {base_image}\nLABEL chege.base_image="{self.image}"\nUSER root\n{run_line}\nUSER 10001:10001\n'
            logger.info(
                f"Installing {mgr} packages {packages} into {target_tag} (base={base_image})"
            )
            try:
                _image, logs = client.images.build(
                    fileobj=io.BytesIO(dockerfile.encode("utf-8")),
                    tag=target_tag,
                    rm=True,
                    forcerm=True,
                    timeout=timeout,
                )
            except BuildError as exc:
                err_lines = []
                for chunk in getattr(exc, "build_log", []) or []:
                    if isinstance(chunk, dict):
                        msg = chunk.get("stream") or chunk.get("error") or ""
                        if msg:
                            err_lines.append(msg.rstrip())
                err_text = "\n".join(err_lines[-40:]) or str(exc)
                record_sandbox_event(
                    project_slug=self.project_slug,
                    action="image.built",
                    container_name=self.container_name,
                    image_tag=target_tag,
                    base_image=base_image,
                    manager=mgr,
                    packages=packages,
                    status="error",
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    details=err_text,
                    session_id=self._session_id,
                    run_id=self._run_id,
                )
                return (1, "", err_text)
            except Exception as exc:
                record_sandbox_event(
                    project_slug=self.project_slug,
                    action="image.built",
                    container_name=self.container_name,
                    image_tag=target_tag,
                    base_image=base_image,
                    manager=mgr,
                    packages=packages,
                    status="error",
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    details=str(exc),
                    session_id=self._session_id,
                    run_id=self._run_id,
                )
                return (1, "", f"Package install build failed: {exc}")

            out_lines = []
            for chunk in logs or []:
                if isinstance(chunk, dict):
                    msg = chunk.get("stream") or ""
                    if msg.strip():
                        out_lines.append(msg.rstrip())

            record_sandbox_event(
                project_slug=self.project_slug,
                action="image.built",
                container_name=self.container_name,
                image_tag=target_tag,
                base_image=base_image,
                manager=mgr,
                packages=packages,
                status="ok",
                duration_ms=int((time.monotonic() - t0) * 1000),
                details=f"Installed ({mgr}): {', '.join(packages)}",
                session_id=self._session_id,
                run_id=self._run_id,
            )

            # Recreate the project container from the updated image with all hardening flags intact.
            try:
                old = client.containers.get(self.container_name)
                old.remove(force=True)
                record_sandbox_event(
                    project_slug=self.project_slug,
                    action="container.removed",
                    container_name=self.container_name,
                    image_tag=target_tag,
                    base_image=self.image,
                    status="ok",
                    details="Removed previous container to apply updated image",
                    session_id=self._session_id,
                    run_id=self._run_id,
                )
            except NotFound:
                pass
            except Exception as exc:
                logger.warning(f"Failed removing old sandbox container {self.container_name}: {exc}")

            self._processes.clear()
            self._find_or_create_container(client)
            summary = f"Installed ({mgr}): {', '.join(packages)} into {target_tag} and restarted hardened sandbox."
            tail = "\n".join(out_lines[-20:])
            return (0, f"{summary}\n{tail}".strip(), "")

        lock = get_project_install_lock(self.project_slug)
        async with lock:
            return await asyncio.to_thread(_build_and_recreate)

    def remove_container(self, *, reason: str = "Removed via API", action: str = "container.removed") -> bool:
        from docker.errors import NotFound

        client = self._get_client()
        container = None
        try:
            container = client.containers.get(self.container_name)
        except NotFound:
            # Case-insensitive fallback (e.g. lowercased image slug 'wow-c-and-cpp'
            # matching mixed-case container 'chege-agent-sandbox-Wow-c-and-cpp').
            target_lc = self.container_name.lower()
            prefix_lc = f"{self.container_prefix}-".lower()
            try:
                for c in client.containers.list(all=True):
                    cname = (c.name or "").lstrip("/")
                    if cname.lower().startswith(prefix_lc) and cname.lower() == target_lc:
                        container = c
                        break
            except Exception:
                container = None
        if container is None:
            return False

        actual_name = (container.name or self.container_name).lstrip("/")
        container.remove(force=True)
        self._processes.clear()
        _PROJECT_LAST_USED.pop(self.project_slug, None)
        record_sandbox_event(
            project_slug=self.project_slug,
            action=action,
            container_name=actual_name,
            image_tag=self._project_image_tag(),
            base_image=self.image,
            status="ok",
            details=reason,
            session_id=self._session_id,
            run_id=self._run_id,
        )
        return True

    def remove_image(self, *, reason: str = "Removed via API") -> dict[str, bool]:
        from docker.errors import ImageNotFound

        container_removed = self.remove_container(reason=f"Removed before deleting image ({reason})")
        client = self._get_client()
        tag = self._project_image_tag()
        image_removed = False
        try:
            client.images.remove(tag, force=True)
            image_removed = True
            record_sandbox_event(
                project_slug=self.project_slug,
                action="image.removed",
                container_name=self.container_name,
                image_tag=tag,
                base_image=self.image,
                status="ok",
                details=reason,
                session_id=self._session_id,
                run_id=self._run_id,
            )
        except ImageNotFound:
            pass
        return {"container_removed": container_removed, "image_removed": image_removed}

    def recreate_container(self, *, reason: str = "Recreated via API") -> str:
        self.remove_container(reason=reason)
        client = self._get_client()
        container = self._find_or_create_container(client)
        return container.name
