"""Tests for the citation verifier."""

import subprocess
import sys
from pathlib import Path

import pytest

from issuescout.models.candidate import Candidate
from issuescout.models.citation import Citation
from issuescout.models.localization import LocalizationResult
from issuescout.models.verifier import VerdictReason, VerificationReport
from issuescout.verifier import GitObjectCache, SymbolRegistry, verify_citation, verify_localization
from issuescout.verifier.symbols import PythonSymbolExtractor

from .conftest import LOAD_RANGE, _add_commit_to_bare, _init_bare_repo

SYMBOL_SOURCE = '''"""Docstring."""

import decorator

@decorator
def top():
    def inner():
        pass

    return inner

class Outer:
    class Inner:
        def method(self):
            pass

'''
# Verified ranges: top: 5-10 (decorators included), top.inner: 7-8,
# Outer: 12-15, Outer.Inner: 13-15, Outer.Inner.method: 14-15.

BROKEN_SOURCE = """def target():
    return 1

def oops(
"""
# Syntax error at the end of the file (unclosed paren). The tree-sitter
# partial tree still yields `target` (lines 1-2) as a valid definition.

LINE_COUNTING_SOURCE = (
    "line one\r\n"  # CRLF terminator
    "line two\r\n"  # CRLF terminator
    "line three"  # no trailing newline
)


def _citation(
    path: str,
    commit_sha: str,
    *,
    line_start: int = LOAD_RANGE[0],
    line_end: int = LOAD_RANGE[1],
    symbol: str | None = None,
) -> Citation:
    return Citation(
        path=path,
        symbol=symbol,
        line_start=line_start,
        line_end=line_end,
        commit_sha=commit_sha,
        rationale="test",
    )


def _result(*citations: Citation, **kwargs) -> LocalizationResult:
    candidates = [
        Candidate(citation=c, score=float(0.9 - 0.1 * i), evidence=["evidence"])
        for i, c in enumerate(citations)
    ]
    return LocalizationResult(candidates=candidates, trace_id="t", **kwargs)


def _verdict_for(result: LocalizationResult, bare: Path, sha: str) -> VerificationReport:
    return verify_localization(result, bare, sha)


def _commit_file(bare: Path, filename: str, content: str, message: str) -> str:
    """Commit `filename` (creating parent dirs) in a fresh worktree."""

    def _commit(worktree: Path) -> None:
        target = worktree / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))
        subprocess.run(["git", "add", filename], cwd=worktree, check=True, capture_output=True)

    return _add_commit_to_bare(bare, _commit, message)


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestValidCitation:
    def test_valid_citation_with_symbol(self, stable_bare: tuple[Path, str]) -> None:
        bare, sha = stable_bare
        report = _verdict_for(_result(_citation("src/stable.py", sha, symbol="load")), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.OK
        assert report.valid_candidates == [0]
        assert report.valid_count == 1
        assert report.citation_validity_rate == 1.0

    def test_valid_citation_without_symbol(self, stable_bare: tuple[Path, str]) -> None:
        bare, sha = stable_bare
        report = _verdict_for(_result(_citation("src/stable.py", sha)), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.OK

    def test_qualified_symbol_citation(self, tmp_path: Path) -> None:
        bare = tmp_path / "q.git"
        _init_bare_repo(bare)
        sha = _commit_file(bare, "src/symbols.py", SYMBOL_SOURCE, "Add symbols")
        citation = _citation(
            "src/symbols.py", sha, line_start=13, line_end=15, symbol="Outer.Inner.method"
        )
        report = _verdict_for(_result(citation), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.OK

    def test_mixed_candidates_strict_drop(self, stable_bare: tuple[Path, str]) -> None:
        """A candidate with a failing citation is dropped; valid ones keep their index."""
        bare, sha = stable_bare
        valid = _citation("src/stable.py", sha, line_start=7, line_end=9, symbol="save")
        bad = _citation("src/missing.py", sha, line_start=1, line_end=1)
        report = _verdict_for(_result(valid, bad), bare, sha)
        assert report.valid_candidates == [0]
        assert report.valid_count == 1
        assert report.total_count == 2
        assert report.citation_validity_rate == 0.5


class TestEmptyResultSet:
    def test_empty_result_sets(self, stable_bare: tuple[Path, str]) -> None:
        bare, sha = stable_bare
        report = _verdict_for(_result(), bare, sha)
        assert report.total_count == 0
        assert report.valid_count == 0
        assert report.citation_validity_rate == 1.0
        assert report.valid_candidates == []
        assert report.verdicts == []


# ---------------------------------------------------------------------------
# Path failures
# ---------------------------------------------------------------------------


class TestPathFailures:
    def test_nonexistent_path(self, stable_bare: tuple[Path, str]) -> None:
        bare, sha = stable_bare
        citation = _citation("src/does_not_exist.py", sha, line_start=1, line_end=1)
        report = _verdict_for(_result(citation), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.PATH_NOT_FOUND

    def test_renamed_file_cites_old_name(self, two_commits_bare: tuple[Path, str, str]) -> None:
        """Citing a.py at commit B (where it was renamed to b.py) fails."""
        bare, _sha_a, sha_b = two_commits_bare
        citation = _citation("a.py", sha_b, line_start=1, line_end=1)
        report = _verdict_for(_result(citation), bare, sha_b)
        assert report.verdicts[0].reason == VerdictReason.PATH_NOT_FOUND

    def test_renamed_file_cites_new_name(self, two_commits_bare: tuple[Path, str, str]) -> None:
        bare, _sha_a, sha_b = two_commits_bare
        citation = _citation("b.py", sha_b, line_start=1, line_end=1)
        report = _verdict_for(_result(citation), bare, sha_b)
        assert report.verdicts[0].reason == VerdictReason.OK

    def test_path_traversal(self, stable_bare: tuple[Path, str]) -> None:
        """Citation with '..' is rejected as PATH_INVALID, never evaluated against git.

        ``model_construct`` bypasses Pydantic's path validator (which already
        rejects '..'); the verifier's own containment check is what is under test.
        """
        bare, sha = stable_bare
        citation = Citation.model_construct(
            path="src/../outside.py",
            symbol=None,
            line_start=1,
            line_end=1,
            commit_sha=sha,
            rationale="test",
        )
        cache = GitObjectCache(bare, sha)
        cache.preload_paths([citation.path])
        verdict = verify_citation(citation, cache, SymbolRegistry())
        assert verdict.reason == VerdictReason.PATH_INVALID

    def test_symlink_rejected(self, symlink_bare: tuple[Path, str]) -> None:
        bare, sha = symlink_bare
        citation = _citation("src/link.txt", sha, line_start=1, line_end=1)
        report = _verdict_for(_result(citation), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.NOT_A_FILE
        assert "symlink" in report.verdicts[0].detail

    def test_gitlink_submodule_rejected(self, gitlink_bare: tuple[Path, str]) -> None:
        bare, sha = gitlink_bare
        citation = _citation("submodule", sha, line_start=1, line_end=1)
        report = _verdict_for(_result(citation), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.NOT_A_FILE
        assert "submodule" in report.verdicts[0].detail

    def test_directory_rejected(self, stable_bare: tuple[Path, str]) -> None:
        bare, sha = stable_bare
        citation = _citation("src", sha, line_start=1, line_end=1)
        report = _verdict_for(_result(citation), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.NOT_A_FILE
        assert "directory" in report.verdicts[0].detail


# ---------------------------------------------------------------------------
# Binary / size failures
# ---------------------------------------------------------------------------


class TestBinaryAndSize:
    def test_binary_file_rejected(self, tmp_path: Path) -> None:
        bare = tmp_path / "bin.git"
        _init_bare_repo(bare)

        def _commit(worktree: Path) -> None:
            (worktree / "blob.bin").write_bytes(b"\x00\x01\x02")
            subprocess.run(["git", "add", "blob.bin"], cwd=worktree, check=True)

        sha = _add_commit_to_bare(bare, _commit, "Add binary")
        citation = _citation("blob.bin", sha, line_start=1, line_end=1)
        report = _verdict_for(_result(citation), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.BINARY_OR_TOO_LARGE

    def test_too_large_file_rejected(self, stable_bare: tuple[Path, str]) -> None:
        """A 3-line file with max_file_size=2 bytes is BINARY_OR_TOO_LARGE."""
        bare, sha = stable_bare
        citation = _citation("src/stable.py", sha)
        report = verify_localization(_result(citation), bare, sha, max_file_size=2)
        assert report.verdicts[0].reason == VerdictReason.BINARY_OR_TOO_LARGE
        assert "too large" in report.verdicts[0].detail.lower()


# ---------------------------------------------------------------------------
# Line range failures
# ---------------------------------------------------------------------------


class TestLineRanges:
    def test_line_end_past_eof(self, stable_bare: tuple[Path, str]) -> None:
        bare, sha = stable_bare
        citation = _citation("src/stable.py", sha, line_start=1, line_end=1000)
        report = _verdict_for(_result(citation), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.LINE_RANGE_INVALID

    def test_line_range_edge_counts_no_trailing_newline(self, tmp_path: Path) -> None:
        """LINE_COUNTING_SOURCE: 2 CRLF lines + 1 unterminated = 3 lines total.

        line_end=3 is OK; line_end=4 is past EOF.
        """
        bare = tmp_path / "lc.git"
        _init_bare_repo(bare)
        sha = _commit_file(bare, "lc.py", LINE_COUNTING_SOURCE, "Add lc.py")
        ok = _citation("lc.py", sha, line_start=1, line_end=3)
        past = _citation("lc.py", sha, line_start=1, line_end=4)
        report = _verdict_for(_result(ok, past), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.OK
        assert report.verdicts[1].reason == VerdictReason.LINE_RANGE_INVALID

    def test_empty_file_has_zero_lines(self, tmp_path: Path) -> None:
        bare = tmp_path / "empty.git"
        _init_bare_repo(bare)
        sha = _commit_file(bare, "empty.py", "", "Add empty.py")
        citation = _citation("empty.py", sha, line_start=1, line_end=1)
        report = _verdict_for(_result(citation), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.LINE_RANGE_INVALID
        assert "0 lines" in report.verdicts[0].detail


# ---------------------------------------------------------------------------
# Symbol failures
# ---------------------------------------------------------------------------


class TestSymbols:
    def test_symbol_missing(self, stable_bare: tuple[Path, str]) -> None:
        bare, sha = stable_bare
        citation = _citation("src/stable.py", sha, symbol="no_such_function")
        report = _verdict_for(_result(citation), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.SYMBOL_NOT_FOUND

    def test_symbol_range_mismatch(self, stable_bare: tuple[Path, str]) -> None:
        """Citing `save` but pointing at `load`'s lines: name matches, range doesn't."""
        bare, sha = stable_bare
        citation = _citation(
            "src/stable.py",
            sha,
            line_start=LOAD_RANGE[0],
            line_end=LOAD_RANGE[1],
            symbol="save",
        )
        report = _verdict_for(_result(citation), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.SYMBOL_RANGE_MISMATCH

    def test_bare_name_matches_nested_symbol(self, tmp_path: Path) -> None:
        """`inner` (nested in top) is extractable; the bare citation at 6-7
        overlaps the verified nested range 7-8."""
        bare = tmp_path / "nested.git"
        _init_bare_repo(bare)
        sha = _commit_file(bare, "src/nested.py", SYMBOL_SOURCE, "Add nested")
        citation = _citation("src/nested.py", sha, line_start=6, line_end=7, symbol="inner")
        report = _verdict_for(_result(citation), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.OK

    def test_qualified_citation_must_match_exactly(self, tmp_path: Path) -> None:
        """`top` qualified as `fake.top` must fail even though `top` exists."""
        bare = tmp_path / "exact.git"
        _init_bare_repo(bare)
        sha = _commit_file(bare, "src/exact.py", SYMBOL_SOURCE, "Add exact")
        citation = _citation("src/exact.py", sha, line_start=5, line_end=11, symbol="fake.top")
        report = _verdict_for(_result(citation), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.SYMBOL_NOT_FOUND

    def test_decorated_range_includes_decorators(self, tmp_path: Path) -> None:
        """`top` starts at the @decorator line (5), so range 5-5 overlaps."""
        bare = tmp_path / "dec.git"
        _init_bare_repo(bare)
        sha = _commit_file(bare, "src/dec.py", SYMBOL_SOURCE, "Add dec")
        cache = GitObjectCache(bare, sha)
        cache.preload_paths(["src/dec.py"])
        blob = cache.read_blob_bytes("src/dec.py")
        symbols = PythonSymbolExtractor().extract(blob)
        top = next(s for s in symbols if s.name == "top")
        assert top.start_line == 5

    def test_broken_python_partial_tree(self, tmp_path: Path) -> None:
        """Syntax-error file: the tree-sitter partial tree still yields `target`."""
        bare = tmp_path / "broken.git"
        _init_bare_repo(bare)
        sha = _commit_file(bare, "src/broken.py", BROKEN_SOURCE, "Add broken")
        citation = _citation("src/broken.py", sha, line_start=1, line_end=2, symbol="target")
        report = _verdict_for(_result(citation), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.OK

    def test_unsupported_language_rejected(self, tmp_path: Path) -> None:
        bare = tmp_path / "unsup.git"
        _init_bare_repo(bare)
        sha = _commit_file(bare, "script.rb", "def foo; end\n", "Add script.rb")
        citation = _citation("script.rb", sha, line_start=1, line_end=1, symbol="foo")
        report = _verdict_for(_result(citation), bare, sha)
        assert report.verdicts[0].reason == VerdictReason.UNSUPPORTED_LANGUAGE


# ---------------------------------------------------------------------------
# Commit-SHA discipline
# ---------------------------------------------------------------------------


class TestCommitSha:
    def test_commit_mismatch_raises(self, two_commits_bare: tuple[Path, str, str]) -> None:
        bare, sha_a, sha_b = two_commits_bare
        result = _result(_citation("a.py", sha_a, line_start=1, line_end=1))
        with pytest.raises(ValueError, match="cites commit"):
            verify_localization(result, bare, sha_b)


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------


class TestDeterminism:
    def test_two_runs_identical(self, stable_bare: tuple[Path, str]) -> None:
        bare, sha = stable_bare
        citations = [
            _citation("src/stable.py", sha, symbol="load"),
            _citation("src/stable.py", sha, line_start=1, line_end=9, symbol="save"),
            _citation("src/stable.py", sha, symbol="missing"),
        ]
        report_1 = _verdict_for(_result(*citations), bare, sha)
        report_2 = _verdict_for(_result(*citations), bare, sha)
        assert report_1.model_dump() == report_2.model_dump()


# ---------------------------------------------------------------------------
# No-LLM (zero LLM imports)
# ---------------------------------------------------------------------------


class TestNoLlmImports:
    def test_verifier_imports_no_llm(self, tmp_path: Path) -> None:
        """Fresh subprocess: import issuescout.verifier, assert no LLM SDKs load.

        Stronger than grepping sources: a transitive import of litellm/openai/
        anthropic would appear in sys.modules.
        """
        script = (
            "import issuescout.verifier as v; "
            "mods = [m for m in ('litellm', 'openai', 'anthropic')"
            " if m in __import__('sys').modules]; "
            "assert not mods, f'LLM SDKs imported: {mods}'"
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=tmp_path,
            check=False,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# Pluggability smoke test
# ---------------------------------------------------------------------------


class TestRegistryPluggability:
    def test_register_custom_extractor(self, tmp_path: Path) -> None:
        """A custom extractor for .txt is registered and used; .py still works."""

        class _FakeExtractor:
            def extract(self, file_bytes: bytes):
                from issuescout.verifier.symbols import ExtractedSymbol

                return [
                    ExtractedSymbol(
                        name="text_marker",
                        qualified_name="text_marker",
                        start_line=1,
                        end_line=file_bytes.count(b"\n"),
                    )
                ]

        bare = tmp_path / "plug.git"
        _init_bare_repo(bare)
        sha = _commit_file(bare, "notes.txt", "line one\nline two\n", "Add notes.txt")
        registry = SymbolRegistry()
        registry.register(".txt", _FakeExtractor())

        citation = _citation("notes.txt", sha, line_start=1, line_end=1, symbol="text_marker")
        report = verify_localization(_result(citation), bare, sha, registry=registry)
        assert report.verdicts[0].reason == VerdictReason.OK
