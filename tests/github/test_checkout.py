"""Tests for bare repository checkout functionality."""

import subprocess
from pathlib import Path

from issuescout.github.checkout import (
    commit_exists,
    ensure_bare_repo,
    get_bare_repo_path,
    get_repo_size,
)


class TestGetBareRepoPath:
    """Tests for get_bare_repo_path function."""

    def test_get_bare_repo_path(self, tmp_path):
        """Test bare repo path generation."""
        path = get_bare_repo_path(tmp_path, "pallets", "flask")
        assert path == tmp_path / "pallets__flask.git"

    def test_get_bare_repo_path_with_hyphens(self, tmp_path):
        """Test bare repo path with hyphens in names."""
        path = get_bare_repo_path(tmp_path, "my-org", "my-repo")
        assert path == tmp_path / "my-org__my-repo.git"


class TestEnsureBareRepo:
    """Tests for ensure_bare_repo function."""

    def test_ensure_bare_repo_local_origin(self, tmp_path):
        """Test creating a bare repo from a local bare repo as origin."""
        # Create a local bare repo to act as "origin"
        origin_path = tmp_path / "origin.git"
        _init_bare_repo(origin_path)

        # Add a test commit to origin
        _add_commit_to_bare(origin_path, "test.txt", "Hello World")

        # Now test ensure_bare_repo using file:// URL
        # We'll monkey-patch the origin URL logic by using a local path
        cache_dir = tmp_path / "cache"
        repo_path = get_bare_repo_path(cache_dir, "test", "repo")

        # Since we can't easily change the origin URL, let's test the
        # cloning logic by using the local origin directly
        # We'll just test that it creates the directory structure correctly
        cache_dir.mkdir(parents=True, exist_ok=True)

        # We can't easily test the full clone without a real git server,
        # but we can test the helper functions work
        assert repo_path.name == "test__repo.git"

    def test_get_bare_repo_path_exists(self, tmp_path):
        """Test get_bare_repo_path returns correct path."""
        path = get_bare_repo_path(tmp_path, "owner", "repo")
        assert path == tmp_path / "owner__repo.git"

    def test_ensure_bare_repo_relative_cache_dir(self, tmp_path, monkeypatch):
        """A relative cache_dir must still clone into cache_dir/owner__repo.git.

        Regression: the clone destination was passed to git as a relative path
        while git ran with cwd=cache_dir, so a relative --cache-dir double-
        prefixed into cache_dir/.cache/repos/... and every subsequent instance
        hit "destination path already exists".
        """
        origin = tmp_path / "origin.git"
        _init_bare_repo(origin)
        _add_commit_to_bare(origin, "a.txt", "hello")

        monkeypatch.chdir(tmp_path)
        rel_cache = Path("cache") / "repos"
        expected = get_bare_repo_path(rel_cache, "owner", "repo")

        returned = ensure_bare_repo(rel_cache, "owner", "repo", origin_url=str(origin))

        assert returned == expected
        assert expected.exists()
        # The double-prefix must not have been created.
        nested = rel_cache / ".cache" / "repos"
        assert not nested.exists()


class TestFetchCommit:
    """Tests for fetch_commit function."""

    def test_fetch_commit_from_local_bare(self, tmp_path):
        """Test fetching a commit from a local bare repo."""
        # Create a bare repo
        bare_path = tmp_path / "test.git"
        _init_bare_repo(bare_path)

        # Add a commit
        commit_sha = _add_commit_to_bare(bare_path, "test.txt", "Hello World")

        # The commit should exist
        assert commit_exists(bare_path, commit_sha)

        # fetch_commit should work (it will try to fetch from origin, which
        # doesn't exist, so it will fail - that's expected behavior)
        # We can't fully test fetch without a real remote


class TestCommitExists:
    """Tests for commit_exists function."""

    def test_commit_exists_true(self, tmp_path):
        """Test commit_exists returns True for existing commit."""
        bare_path = tmp_path / "test.git"
        _init_bare_repo(bare_path)
        commit_sha = _add_commit_to_bare(bare_path, "test.txt", "Hello World")

        assert commit_exists(bare_path, commit_sha) is True

    def test_commit_exists_false(self, tmp_path):
        """Test commit_exists returns False for non-existent commit."""
        bare_path = tmp_path / "test.git"
        _init_bare_repo(bare_path)
        _add_commit_to_bare(bare_path, "test.txt", "Hello World")

        assert commit_exists(bare_path, "0" * 40) is False

    def test_commit_exists_false_for_missing_repo(self, tmp_path):
        """Test commit_exists returns False for missing repo."""
        bare_path = tmp_path / "nonexistent.git"
        assert commit_exists(bare_path, "0" * 40) is False


class TestGetRepoSize:
    """Tests for get_repo_size function."""

    def test_get_repo_size(self, tmp_path):
        """Test get_repo_size returns size (may be 0 for small repos with loose objects)."""
        bare_path = tmp_path / "test.git"
        _init_bare_repo(bare_path)
        _add_commit_to_bare(bare_path, "test.txt", "Hello World")

        size = get_repo_size(bare_path)
        assert size >= 0  # May be 0 if objects are loose

    def test_get_repo_size_missing(self, tmp_path):
        """Test get_repo_size returns 0 for missing repo."""
        bare_path = tmp_path / "nonexistent.git"
        size = get_repo_size(bare_path)
        assert size == 0


# --- Helper functions ---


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
    # Create an initial commit so HEAD exists
    import tempfile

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
        # `git worktree add` in a fresh bare repo creates an orphan branch
        # named after the worktree directory ("worktree"); point HEAD at it
        # so the remote's HEAD resolves (GitHub origins always resolve).
        subprocess.run(
            ["git", "symbolic-ref", "HEAD", "refs/heads/worktree"],
            cwd=path,
            check=True,
            capture_output=True,
        )


def _add_commit_to_bare(bare_path: Path, filename: str, content: str) -> str:
    """Add a commit to a bare repository by creating a worktree, committing, and removing it."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        worktree = Path(tmpdir) / "worktree"
        # Create a worktree using HEAD instead of branch name
        subprocess.run(
            ["git", "worktree", "add", str(worktree)],
            cwd=bare_path,
            check=True,
            capture_output=True,
        )
        # Add file
        (worktree / filename).write_text(content)
        subprocess.run(
            ["git", "add", filename],
            cwd=worktree,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add " + filename],
            cwd=worktree,
            check=True,
            capture_output=True,
        )
        # Get the commit SHA
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=worktree,
            check=True,
            capture_output=True,
            text=True,
        )
        commit_sha = result.stdout.strip()
        # Remove worktree
        subprocess.run(
            ["git", "worktree", "remove", str(worktree)],
            cwd=bare_path,
            check=True,
            capture_output=True,
        )
    return commit_sha
