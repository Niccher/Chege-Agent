"""Unit tests for dynamic .env and secret generation in scripts/deploy.sh."""

from pathlib import Path
import re
import shutil
import stat
import subprocess

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_SH = REPO_ROOT / "scripts" / "deploy.sh"
ENV_EXAMPLE = REPO_ROOT / ".env.example"


def _run_bash(script: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )


def test_generate_service_secret_format_uniqueness_and_dsn_safety(tmp_path: Path):
    proc = _run_bash(
        f'source "{DEPLOY_SH}"\n'
        's1=$(generate_service_secret "chege-agent-postgres")\n'
        's2=$(generate_service_secret "chege-agent-postgres")\n'
        'printf "%s\\n%s\\n" "$s1" "$s2"\n',
        cwd=tmp_path,
    )
    s1, s2 = proc.stdout.strip().splitlines()
    pattern = re.compile(r"^chege-agent-postgres_\d{4}_\d{2}_\d{2}_[0-9a-f]{16}$")
    assert pattern.match(s1), f"Unexpected secret format: {s1}"
    assert pattern.match(s2), f"Unexpected secret format: {s2}"
    assert s1 != s2
    # Must be strictly URL/DSN-safe for postgresql+psycopg://user:pw@host/db
    assert not any(ch in s1 for ch in "@:/?#% ")


def test_sync_env_creates_0600_env_and_generates_dynamic_postgres_password(tmp_path: Path):
    shutil.copy(ENV_EXAMPLE, tmp_path / ".env.example")

    _run_bash(
        f'source "{DEPLOY_SH}"\n'
        "WITH_POSTGRES=true\n"
        "ISOLATED=true\n"
        "sync_env\n",
        cwd=tmp_path,
    )

    env_file = tmp_path / ".env"
    assert env_file.exists()
    mode = stat.S_IMODE(env_file.stat().st_mode)
    assert mode == 0o600, f"Expected 0600 on .env, got {oct(mode)}"

    content = env_file.read_text(encoding="utf-8")
    match = re.search(r"^POSTGRES_PASSWORD=(.+)$", content, re.MULTILINE)
    assert match is not None
    pw = match.group(1).strip()
    assert pw != "change-me-generate-a-random-one"
    assert re.match(r"^chege-agent-local-postgres_\d{4}_\d{2}_\d{2}_[0-9a-f]{16}$", pw)


def test_sync_env_is_idempotent_for_existing_postgres_password(tmp_path: Path):
    shutil.copy(ENV_EXAMPLE, tmp_path / ".env.example")
    env_file = tmp_path / ".env"
    env_file.write_text(
        ENV_EXAMPLE.read_text(encoding="utf-8").replace(
            "POSTGRES_PASSWORD=change-me-generate-a-random-one",
            "POSTGRES_PASSWORD=existing_custom_secret_2026",
        ),
        encoding="utf-8",
    )

    _run_bash(
        f'source "{DEPLOY_SH}"\n'
        "WITH_POSTGRES=true\n"
        "ISOLATED=false\n"
        "sync_env\n",
        cwd=tmp_path,
    )

    content = env_file.read_text(encoding="utf-8")
    assert "POSTGRES_PASSWORD=existing_custom_secret_2026" in content
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
