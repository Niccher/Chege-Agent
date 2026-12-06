"""Single source of truth for the Chege Agent release version and build metadata."""

from functools import lru_cache
import os
from pathlib import Path
import subprocess

__version__ = "0.3.1"


@lru_cache(maxsize=1)
def get_build_info() -> dict[str, str]:
    """Return version and Git commit metadata (env build args first, local git fallback)."""
    commit = os.environ.get("CHEGE_GIT_COMMIT", "").strip()
    commit_time = os.environ.get("CHEGE_GIT_COMMIT_TIME", "").strip()
    build_time = os.environ.get("CHEGE_BUILD_TIME", "").strip()

    if not commit or commit == "unknown":
        try:
            repo_root = Path(__file__).resolve().parents[2]
            proc = subprocess.run(
                ["git", "log", "-1", "--format=%H|%cI"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if proc.returncode == 0 and "|" in proc.stdout:
                parts = proc.stdout.strip().split("|", 1)
                if parts[0]:
                    commit = parts[0].strip()
                if len(parts) > 1 and parts[1] and not commit_time:
                    commit_time = parts[1].strip()
        except Exception:
            pass

    commit_short = commit[:7] if commit and commit != "unknown" else "dev"
    return {
        "version": __version__,
        "git_commit": commit or "unknown",
        "git_commit_short": commit_short,
        "git_commit_time": commit_time,
        "build_time": build_time,
    }
