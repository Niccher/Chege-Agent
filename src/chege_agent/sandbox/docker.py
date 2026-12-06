import asyncio
import io
import re
import shlex
from pathlib import Path
from typing import Any, AsyncIterator

from chege_agent.core.logging import get_logger
from chege_agent.sandbox.base import BaseSandbox, ProcessInfo
from chege_agent.security.paths import resolve_in

logger = get_logger("sandbox.docker")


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

    def _find_or_create_container(self, client):
        from docker.errors import NotFound

        try:
            container = client.containers.get(self.container_name)
        except NotFound:
            target_image = self._effective_image(client)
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
            except Exception as exc:
                raise DockerSandboxError(
                    f"Could not create sandbox container from '{target_image}'. "
                    f"Build it with: docker build -f docker/sandbox.Dockerfile -t {self.image} docker. "
                    f"Original error: {exc}"
                ) from exc

        if container.status != "running":
            try:
                container.start()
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

        Preserves network_mode="none", read_only=True, user=10001, and cap_drop=["ALL"]
        on the live project sandbox container by running installation only in an ephemeral
        Docker build layer.
        """
        if manager not in ("apt", "pip", "npm"):
            return (1, "", f"Unsupported package manager '{manager}'. Allowed: apt, pip, npm.")
        if not packages:
            return (1, "", "No packages specified.")

        quoted = " ".join(shlex.quote(p) for p in packages)
        if manager == "apt":
            run_line = (
                f"RUN apt-get update && "
                f"DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends {quoted} && "
                f"rm -rf /var/lib/apt/lists/*"
            )
        elif manager == "pip":
            run_line = f"RUN pip install --no-cache-dir {quoted}"
        else:
            run_line = f"RUN npm install -g {quoted}"

        def _build_and_recreate() -> tuple[int, str, str]:
            from docker.errors import BuildError, NotFound

            client = self._get_client()
            base_image = self._effective_image(client)
            target_tag = self._project_image_tag()
            dockerfile = f"FROM {base_image}\nUSER root\n{run_line}\nUSER 10001:10001\n"
            logger.info(
                f"Installing {manager} packages {packages} into {target_tag} (base={base_image})"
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
                return (1, "", "\n".join(err_lines[-40:]) or str(exc))
            except Exception as exc:
                return (1, "", f"Package install build failed: {exc}")

            out_lines = []
            for chunk in logs or []:
                if isinstance(chunk, dict):
                    msg = chunk.get("stream") or ""
                    if msg.strip():
                        out_lines.append(msg.rstrip())

            # Recreate the project container from the updated image with all hardening flags intact.
            try:
                old = client.containers.get(self.container_name)
                old.remove(force=True)
            except NotFound:
                pass
            except Exception as exc:
                logger.warning(f"Failed removing old sandbox container {self.container_name}: {exc}")

            self._processes.clear()
            self._find_or_create_container(client)
            summary = f"Installed ({manager}): {', '.join(packages)} into {target_tag} and restarted hardened sandbox."
            tail = "\n".join(out_lines[-20:])
            return (0, f"{summary}\n{tail}".strip(), "")

        return await asyncio.to_thread(_build_and_recreate)
