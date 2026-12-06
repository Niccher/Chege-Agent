import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from sqlmodel import Session
from backend.app.core.logging import get_logger
from backend.app.db.models import Checkpoint

logger = get_logger("agent.checkpoints")

_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


class CheckpointManager:
    """Manages git-based workspace checkpoints and undo/revert actions (RT-04)."""

    @staticmethod
    def is_git_workspace(workspace_root: Path) -> bool:
        """Check if workspace_root is inside an initialized Git repository."""
        try:
            res = subprocess.run(
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=workspace_root,
                capture_output=True,
                text=True,
            )
            return res.returncode == 0 and res.stdout.strip() == "true"
        except Exception:
            return False

    @staticmethod
    def create_checkpoint(workspace_root: Path, run_id: str, project_id: str, db: Session) -> str | None:
        """Create a non-destructive git checkpoint commit before a run begins.

        Uses a temporary GIT_INDEX_FILE so the user's real staging area is never
        mutated by checkpoint creation.
        """
        if not CheckpointManager.is_git_workspace(workspace_root):
            logger.debug(f"Skipping checkpoint creation: '{workspace_root}' is not an initialized Git repository.")
            return None

        tmp_index: Path | None = None
        try:
            head_res = subprocess.run(
                ["git", "rev-parse", "--verify", "HEAD"],
                cwd=workspace_root,
                capture_output=True,
                text=True,
            )
            head_sha = head_res.stdout.strip() if head_res.returncode == 0 else ""

            status_res = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=workspace_root,
                capture_output=True,
                text=True,
            )
            is_dirty = bool(status_res.returncode == 0 and status_res.stdout.strip())

            commit_sha = head_sha
            if is_dirty:
                # Copy the existing git index into a temporary file so `git add -A`
                # snapshots untracked and modified files without touching `.git/index`.
                git_dir_res = subprocess.run(
                    ["git", "rev-parse", "--git-dir"],
                    cwd=workspace_root,
                    capture_output=True,
                    text=True,
                )
                git_dir = (workspace_root / git_dir_res.stdout.strip()).resolve()
                real_index = git_dir / "index"
                fd, tmp_name = tempfile.mkstemp(prefix="chege-idx-", dir=str(git_dir))
                os.close(fd)
                tmp_index = Path(tmp_name)
                if real_index.exists():
                    shutil.copy2(real_index, tmp_index)
                else:
                    tmp_index.unlink(missing_ok=True)

                env = os.environ.copy()
                env["GIT_INDEX_FILE"] = str(tmp_index)

                subprocess.run(["git", "add", "-A"], cwd=workspace_root, env=env, capture_output=True, check=True)
                tree_res = subprocess.run(
                    ["git", "write-tree"],
                    cwd=workspace_root,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                tree_sha = tree_res.stdout.strip()
                commit_cmd = ["git", "commit-tree", tree_sha, "-m", f"checkpoint-{run_id}"]
                if head_sha:
                    commit_cmd.extend(["-p", head_sha])
                commit_res = subprocess.run(
                    commit_cmd,
                    cwd=workspace_root,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                commit_sha = commit_res.stdout.strip()

            if commit_sha:
                # Store in hidden ref so git gc does not prune the snapshot.
                ref_name = f"refs/chege/checkpoints/{run_id}"
                subprocess.run(
                    ["git", "update-ref", ref_name, commit_sha],
                    cwd=workspace_root,
                    capture_output=True,
                )
                cp = Checkpoint(
                    run_id=run_id,
                    project_id=project_id,
                    git_ref=commit_sha,
                    summary=f"Pre-run snapshot for {run_id}",
                )
                db.add(cp)
                db.commit()
                logger.info(f"Created workspace checkpoint for run {run_id}: {commit_sha[:8]}")
                return commit_sha
        except Exception as e:
            logger.warning(f"Could not create git checkpoint for {run_id}: {e}")
        finally:
            if tmp_index is not None:
                tmp_index.unlink(missing_ok=True)
        return None

    @staticmethod
    def revert_run(workspace_root: Path, git_ref: str) -> bool:
        """Revert workspace to checkpoint commit.

        Dirty work is first pushed to a safety stash so a revert never destroys
        unrelated uncommitted changes.
        """
        if not CheckpointManager.is_git_workspace(workspace_root):
            logger.error(f"Cannot revert: '{workspace_root}' is not an initialized Git repository.")
            return False

        clean_ref = (git_ref or "").strip()
        if not _GIT_SHA_RE.fullmatch(clean_ref):
            logger.error(f"Refusing to revert to invalid git_ref: {git_ref!r}")
            return False

        try:
            status = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=workspace_root,
                capture_output=True,
                text=True,
            )
            if status.returncode == 0 and status.stdout.strip():
                subprocess.run(
                    ["git", "stash", "push", "--include-untracked", "-m", "chege-pre-revert-safety"],
                    cwd=workspace_root,
                    capture_output=True,
                    text=True,
                )
                logger.info("Saved dirty workspace to a safety stash before revert.")

            res = subprocess.run(
                ["git", "reset", "--hard", clean_ref],
                cwd=workspace_root,
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                logger.error(f"git reset --hard {clean_ref[:8]} failed: {res.stderr.strip()}")
                return False
            logger.info(f"Reverted workspace to {clean_ref[:8]}: {res.stdout.strip()}")
            return True
        except Exception as e:
            logger.error(f"Failed to revert workspace to {git_ref}: {e}")
            return False
