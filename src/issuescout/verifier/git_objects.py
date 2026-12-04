"""Git object retrieval and inspection for verifier using batch git commands."""

import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

from issuescout.tools.repo import RepoError, validate_path_containment

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GitTreeEntry:
    """Entry information from git ls-tree -l."""

    mode: str
    object_type: str
    sha: str
    size: int | None  # None for commit/tree objects
    path: str

    @property
    def is_symlink(self) -> bool:
        """Return True if mode is 120000 (symlink)."""
        return self.mode == "120000"

    @property
    def is_gitlink(self) -> bool:
        """Return True if mode is 160000 (submodule)."""
        return self.mode == "160000"

    @property
    def is_tree(self) -> bool:
        """Return True if type is tree or mode is 040000."""
        return self.object_type == "tree" or self.mode == "040000"

    @property
    def is_regular_file(self) -> bool:
        """Return True if this is a regular blob file (not symlink/gitlink/tree)."""
        return self.object_type == "blob" and not self.is_symlink and not self.is_gitlink


class GitObjectCache:
    """Cache for git objects and batch ls-tree lookups during a verification run."""

    def __init__(self, bare_repo_path: Path, commit_sha: str) -> None:
        self.bare_repo_path = bare_repo_path
        self.commit_sha = commit_sha
        self._tree_entries: dict[str, GitTreeEntry | None] = {}
        self._blob_cache: dict[str, bytes] = {}

    def preload_paths(self, paths: list[str]) -> None:
        """Preload git ls-tree -z -l info for multiple paths in a single batch git call."""
        if not paths:
            return

        valid_paths = []
        for p in paths:
            try:
                validate_path_containment(self.bare_repo_path, p)
                valid_paths.append(p)
            except Exception:
                self._tree_entries[p] = None

        if not valid_paths:
            return

        # Build git ls-tree pathspec arguments with :(literal) prefix to prevent glob matching
        pathspec_args = [f":(literal){p}" for p in valid_paths]

        # Break into chunks of 100 paths to prevent OS arg length overflow
        chunk_size = 100
        for i in range(0, len(valid_paths), chunk_size):
            chunk_paths = valid_paths[i : i + chunk_size]
            chunk_args = pathspec_args[i : i + chunk_size]

            cmd = ["git", "ls-tree", "-z", "-l", self.commit_sha, "--", *chunk_args]
            try:
                result = subprocess.run(
                    cmd,
                    cwd=self.bare_repo_path,
                    capture_output=True,
                    timeout=30.0,
                    check=True,
                )
            except subprocess.CalledProcessError as e:
                raise RepoError(
                    f"git ls-tree failed for commit {self.commit_sha}: {e.stderr}"
                ) from e

            # Parse NUL-separated records
            found_paths = set()
            raw_records = result.stdout.split(b"\0")
            for record in raw_records:
                if not record:
                    continue
                # Record format: "<mode> <type> <sha> <size>\t<path>"
                # Or for commit/tree without size: "<mode> <type> <sha> -\t<path>"
                tab_idx = record.find(b"\t")
                if tab_idx == -1:
                    continue

                header = record[:tab_idx].decode("utf-8", errors="replace")
                entry_path = record[tab_idx + 1 :].decode("utf-8", errors="replace")

                parts = header.split()
                if len(parts) < 4:
                    continue

                mode, obj_type, obj_sha, size_str = parts[0], parts[1], parts[2], parts[3]
                size = int(size_str) if size_str != "-" and size_str.isdigit() else None

                entry = GitTreeEntry(
                    mode=mode,
                    object_type=obj_type,
                    sha=obj_sha,
                    size=size,
                    path=entry_path,
                )
                self._tree_entries[entry_path] = entry
                found_paths.add(entry_path)

            # Any path requested in chunk but not returned by ls-tree is missing
            for p in chunk_paths:
                if p not in found_paths:
                    self._tree_entries[p] = None

    def get_tree_entry(self, path: str) -> GitTreeEntry | None:
        """Get tree entry for path (preloaded or fetched)."""
        if path not in self._tree_entries:
            self.preload_paths([path])
        return self._tree_entries.get(path)

    def read_blob_bytes(self, path: str, max_size: int = 1_000_000) -> bytes:
        """Read raw blob bytes for a path at commit_sha, with caching."""
        if path in self._blob_cache:
            return self._blob_cache[path]

        entry = self.get_tree_entry(path)
        if entry is None or not entry.is_regular_file:
            raise RepoError(f"File not found or not regular file: {path}")

        if entry.size is not None and entry.size > max_size:
            raise RepoError(f"File too large: {path} ({entry.size} bytes > {max_size})")

        cmd = ["git", "cat-file", "blob", f"{self.commit_sha}:{path}"]
        try:
            result = subprocess.run(
                cmd,
                cwd=self.bare_repo_path,
                capture_output=True,
                timeout=30.0,
                check=True,
            )
            data = result.stdout
            self._blob_cache[path] = data
            return data
        except subprocess.CalledProcessError as e:
            raise RepoError(f"git cat-file failed for {path}: {e.stderr}") from e
