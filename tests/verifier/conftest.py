"""Shared fixtures for verifier tests.

Bare-repo helpers are mirrored from tests/tools/test_repo.py (kept there
to avoid cross-package test imports). All git operations are local to the
repo under test; no network access.
"""

import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

import pytest

# A valid 40-hex commit-like sha for gitlink test entries.
DUMMY_GITLINK_SHA = "a" * 40

# Stable source used across tests; line numbers referenced by tests
# below are 1-indexed.
STABLE_SOURCE = """import json

def load(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)

def save(data: dict, path: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)

"""
# load: lines 3-5, save: lines 7-9.
LOAD_RANGE = (3, 5)
SAVE_RANGE = (7, 9)


def _init_bare_repo(path: Path) -> None:
    """Initialize a bare git repository with an initial commit."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@test.com"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        worktree = Path(tmpdir) / "worktree"
        subprocess.run(
            ["git", "worktree", "add", str(worktree)],
            cwd=path,
            check=True,
            capture_output=True,
        )
        (worktree / "README.md").write_text("# Test Repo\n")
        subprocess.run(
            ["git", "add", "README.md"],
            cwd=worktree,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Initial commit"],
            cwd=worktree,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "worktree", "remove", str(worktree)],
            cwd=path,
            check=True,
            capture_output=True,
        )


def _add_commit_to_bare(
    bare_path: Path,
    commit_fn: Callable[[Path], None],
    message: str,
) -> str:
    """Create a worktree, run commit_fn(worktree), commit with message, return SHA."""
    with tempfile.TemporaryDirectory() as tmpdir:
        worktree = Path(tmpdir) / "worktree"
        subprocess.run(
            ["git", "worktree", "add", str(worktree)],
            cwd=bare_path,
            check=True,
            capture_output=True,
        )
        commit_fn(worktree)
        subprocess.run(
            ["git", "commit", "-m", message],
            cwd=worktree,
            check=True,
            capture_output=True,
        )
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=worktree,
            check=True,
            capture_output=True,
            text=True,
        )
        commit_sha = result.stdout.strip()
        # --force: cacheinfo-staged entries (symlinks, gitlinks) leave the
        # index without matching worktree files, marking the tree "dirty".
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(worktree)],
            cwd=bare_path,
            check=True,
            capture_output=True,
        )
    return commit_sha


def add_stable_commit(bare_path: Path) -> str:
    """Add a commit containing src/stable.py with the standard test source."""

    def _commit(worktree: Path) -> None:
        (worktree / "src").mkdir(parents=True, exist_ok=True)
        (worktree / "src" / "stable.py").write_text(STABLE_SOURCE)
        subprocess.run(["git", "add", "src/stable.py"], cwd=worktree, check=True)

    return _add_commit_to_bare(bare_path, _commit, "Add src/stable.py")


@pytest.fixture
def stable_bare(tmp_path: Path) -> tuple[Path, str]:
    """Bare repo with a stable.py commit; returns (bare_path, commit_sha)."""
    bare = tmp_path / "stable.git"
    _init_bare_repo(bare)
    return bare, add_stable_commit(bare)


@pytest.fixture
def symlink_bare(tmp_path: Path) -> tuple[Path, str]:
    """Bare repo where src/link.txt is a committed symlink (mode 120000)."""
    bare = tmp_path / "sym.git"
    _init_bare_repo(bare)

    def _commit(worktree: Path) -> None:
        target_blob = (
            subprocess.run(
                ["git", "hash-object", "-w", "--stdin"],
                cwd=worktree,
                input=b"real.txt",
                check=True,
                capture_output=True,
            )
            .stdout.decode()
            .strip()
        )
        subprocess.run(
            ["git", "update-index", "--add", "--cacheinfo", f"120000,{target_blob},src/link.txt"],
            cwd=worktree,
            check=True,
            capture_output=True,
        )

    commit_sha = _add_commit_to_bare(bare, _commit, "Add symlink")
    return bare, commit_sha


@pytest.fixture
def gitlink_bare(tmp_path: Path) -> tuple[Path, str]:
    """Bare repo containing a submodule gitlink entry (mode 160000)."""
    bare = tmp_path / "gitlink.git"
    _init_bare_repo(bare)

    def _commit(worktree: Path) -> None:
        subprocess.run(
            [
                "git",
                "update-index",
                "--add",
                "--cacheinfo",
                f"160000,{DUMMY_GITLINK_SHA},submodule",
            ],
            cwd=worktree,
            check=True,
            capture_output=True,
        )

    commit_sha = _add_commit_to_bare(bare, _commit, "Add gitlink")
    return bare, commit_sha


@pytest.fixture
def two_commits_bare(tmp_path: Path) -> tuple[Path, str, str]:
    """Bare repo with two commits: commit A adds a.py, commit B renames it to b.py.

    Returns (bare_path, commit_a_sha, commit_b_sha).
    """
    bare = tmp_path / "rename.git"
    _init_bare_repo(bare)

    def _add_a(worktree: Path) -> None:
        worktree.mkdir(parents=True, exist_ok=True)
        (worktree / "a.py").write_text("x = 1\n")
        subprocess.run(["git", "add", "a.py"], cwd=worktree, check=True, capture_output=True)

    commit_a = _add_commit_to_bare(bare, _add_a, "Add a.py")

    def _rename(worktree: Path) -> None:
        assert worktree.joinpath("a.py").exists()
        worktree.joinpath("a.py").rename(worktree / "b.py")
        subprocess.run(
            ["git", "add", "-A"],
            cwd=worktree,
            check=True,
            capture_output=True,
        )

    commit_b = _add_commit_to_bare(bare, _rename, "Rename a.py to b.py")
    return bare, commit_a, commit_b
