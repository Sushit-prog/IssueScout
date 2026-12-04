"""Citation verification orchestrator.

Deterministic, zero-LLM, no-network verification of citations against
git objects at a cited commit. All path/existence checks go through
``git ls-tree`` at the cited commit — never the working tree.

Verification policy (strict drop)
----------------------------------
A candidate with a failing citation is excluded from
``VerificationReport.valid_candidates``. The verifier never re-scores or
mutates the input (models are frozen); callers decide what to do with
dropped candidates. Rationale: the core product claim is that every
cited path/symbol is verified, so an unverifiable claim is a rejected
claim, not a partial-credit one.

Symbol resolution rules
-----------------------
- The language layer is pluggable via :class:`issuescout.verifier.symbols.SymbolRegistry`.
  Python is registered by default; unsupported languages yield
  ``UNSUPPORTED_LANGUAGE`` (an unverifiable claim counts as rejected).
- Both bare names (``save``) and qualified names (``User.save``) are
  extracted. A bare-name citation passes if it equals any extracted bare
  or qualified name; a qualified citation (contains ``.``) must equal a
  qualified name exactly.
- Nested function/class definitions are extracted under their enclosing
  scope (``outer.inner``), so they count as resolvable symbols.
- A decorated definition's range includes its decorators (range starts at
  the first decorator line, not the ``def``/``class`` line).
- If ``citation.symbol`` is set, the cited line range must overlap at
  least one matching symbol's range; otherwise ``SYMBOL_RANGE_MISMATCH``.

Line counting
-------------
Line count is computed from the blob's own bytes at the cited commit:
``count(b"\\n")`` plus one if the blob is non-empty and does not end in
``b"\\n"``. CRLF endings count correctly (each CRLF contains a LF); an
empty file has zero lines, so any range starting at 1 fails.

Per-citation check order (first failure wins)
---------------------------------------------
1. ``PATH_INVALID``         — absolute path, backslashes, ``..``/``.``
                              segments, or ``//`` (format validation).
2. ``PATH_NOT_FOUND``       — no entry at the cited commit.
3. ``NOT_A_FILE``           — tree (directory), symlink (mode 120000),
                              or submodule gitlink (mode 160000) entry.
4. ``BINARY_OR_TOO_LARGE``  — blob exceeds ``max_file_size`` or contains
                              a NUL byte within its first 8 KiB.
5. ``LINE_RANGE_INVALID``   — ``line_start > line_count``,
                              ``line_end > line_count``, or
                              ``line_start > line_end``.
6. ``SYMBOL_NOT_FOUND``     — citation symbol set but no extracted
                              symbol matches the name rules above.
7. ``SYMBOL_RANGE_MISMATCH``— symbol matches by name but no matching
                              symbol's range overlaps the cited range.
8. ``OK``                   — all checks passed.

Efficiency
----------
All unique citation paths are preloaded with one chunked
``git ls-tree -z -l <sha> -- :(literal)<paths>`` pass per run (chunked
to stay under OS argument-length limits; ``:(literal)`` prevents
glob-character pathspecs from erroring on a non-matching batch).
Blob reads are cached per path within the run.
"""

import logging
from pathlib import Path

from issuescout.models.candidate import Candidate
from issuescout.models.citation import Citation
from issuescout.models.localization import LocalizationResult
from issuescout.models.verifier import CitationVerdict, VerdictReason, VerificationReport
from issuescout.tools.repo import PathContainmentError, validate_path_containment
from issuescout.verifier.git_objects import GitObjectCache
from issuescout.verifier.symbols import SymbolRegistry

logger = logging.getLogger(__name__)

DEFAULT_MAX_FILE_SIZE = 1_000_000  # 1 MB, mirrors tools.repo.DEFAULT_MAX_FILE_SIZE
_BINARY_PROBE_SIZE = 8192  # bytes probed for NUL bytes
_LS_TREE_CHUNK_SIZE = 100  # paths per git invocation


def _count_lines(data: bytes) -> int:
    """Count lines in blob content (CRLF-safe, handles missing trailing newline)."""
    if not data:
        return 0
    lines = data.count(b"\n")
    if not data.endswith(b"\n"):
        lines += 1
    return lines


def _is_binary(data: bytes) -> bool:
    """Heuristic: NUL byte within the first 8 KiB marks the blob binary."""
    return b"\x00" in data[:_BINARY_PROBE_SIZE]


def verify_citation(
    citation: Citation,
    cache: GitObjectCache,
    registry: SymbolRegistry,
    max_file_size: int = DEFAULT_MAX_FILE_SIZE,
) -> CitationVerdict:
    """Verify a single citation against the preloaded git object cache."""
    path = citation.path

    # 1. Path format (defense in depth — Citation validators already reject
    #    these, but the verifier must stand alone on untrusted input).
    try:
        validate_path_containment(cache.bare_repo_path, path)
    except PathContainmentError as e:
        return CitationVerdict(citation=citation, reason=VerdictReason.PATH_INVALID, detail=str(e))

    # 2. Existence at the cited commit.
    entry = cache.get_tree_entry(path)
    if entry is None:
        return CitationVerdict(
            citation=citation,
            reason=VerdictReason.PATH_NOT_FOUND,
            detail=f"No entry '{path}' at commit {cache.commit_sha[:12]}",
        )

    # 3. Reject non-regular-file entries (directory, symlink, submodule).
    if entry.is_symlink or entry.is_gitlink or entry.is_tree:
        kind = "symlink" if entry.is_symlink else "submodule" if entry.is_gitlink else "directory"
        return CitationVerdict(
            citation=citation,
            reason=VerdictReason.NOT_A_FILE,
            detail=f"'{path}' is a {kind} (mode {entry.mode}), not a regular file",
        )

    # 4. Size / binary checks.
    if entry.size is not None and entry.size > max_file_size:
        return CitationVerdict(
            citation=citation,
            reason=VerdictReason.BINARY_OR_TOO_LARGE,
            detail=f"File too large: {entry.size} bytes > {max_file_size}",
        )
    blob = cache.read_blob_bytes(path, max_size=max_file_size)
    if _is_binary(blob):
        return CitationVerdict(
            citation=citation,
            reason=VerdictReason.BINARY_OR_TOO_LARGE,
            detail=f"Binary content (NUL byte in first {_BINARY_PROBE_SIZE} bytes)",
        )

    # 5. Line range validity.
    line_count = _count_lines(blob)
    if citation.line_start < 1 or citation.line_start > citation.line_end:
        return CitationVerdict(
            citation=citation,
            reason=VerdictReason.LINE_RANGE_INVALID,
            detail=(
                f"Range {citation.line_start}-{citation.line_end} is empty or starts before line 1"
            ),
        )
    if citation.line_end > line_count:
        return CitationVerdict(
            citation=citation,
            reason=VerdictReason.LINE_RANGE_INVALID,
            detail=f"Range end {citation.line_end} exceeds file length ({line_count} lines)",
        )

    # 6/7. Symbol checks (only when a symbol is cited).
    if citation.symbol:
        symbols = registry.extract(path, blob)
        if symbols is None:
            return CitationVerdict(
                citation=citation,
                reason=VerdictReason.UNSUPPORTED_LANGUAGE,
                detail=f"Cannot extract symbols from '{path}' (unsupported language)",
            )

        if "." in citation.symbol:
            # Qualified citation must match a qualified name exactly.
            matches = [s for s in symbols if s.qualified_name == citation.symbol]
        else:
            # Bare citation matches any bare name or top-level qualified name.
            matches = [
                s
                for s in symbols
                if s.name == citation.symbol or s.qualified_name == citation.symbol
            ]

        if not matches:
            return CitationVerdict(
                citation=citation,
                reason=VerdictReason.SYMBOL_NOT_FOUND,
                detail=f"Symbol '{citation.symbol}' not found in '{path}'",
            )

        overlapping = [
            s
            for s in matches
            if max(citation.line_start, s.start_line) <= min(citation.line_end, s.end_line)
        ]
        if not overlapping:
            ranges = ", ".join(f"{s.start_line}-{s.end_line}" for s in matches)
            return CitationVerdict(
                citation=citation,
                reason=VerdictReason.SYMBOL_RANGE_MISMATCH,
                detail=(
                    f"Symbol '{citation.symbol}' exists at {ranges} "
                    f"but cited range {citation.line_start}-{citation.line_end} does not overlap"
                ),
            )

    return CitationVerdict(
        citation=citation,
        reason=VerdictReason.OK,
        detail="All checks passed",
    )


def verify_localization(
    result: LocalizationResult,
    bare_repo_path: Path,
    commit_sha: str,
    *,
    registry: SymbolRegistry | None = None,
    max_file_size: int = DEFAULT_MAX_FILE_SIZE,
) -> VerificationReport:
    """Verify all citations in a LocalizationResult against a bare repo.

    Args:
        result: The localization result to verify.
        bare_repo_path: Path to the bare repository containing commit_sha.
        commit_sha: Full commit SHA the result was produced against.
        registry: Optional symbol registry (default: Python registered).
        max_file_size: Maximum blob size in bytes for verification.

    Returns:
        VerificationReport with per-citation verdicts and the indices of
        candidates that survived (strict drop policy).

    Raises:
        ValueError: If any citation's commit_sha differs from commit_sha.
    """
    candidates: list[Candidate] = result.candidates
    for i, candidate in enumerate(candidates):
        if candidate.citation.commit_sha != commit_sha:
            raise ValueError(
                f"Candidate {i} cites commit {candidate.citation.commit_sha[:12]}, "
                f"but verification was requested against {commit_sha[:12]}"
            )

    cache = GitObjectCache(bare_repo_path, commit_sha)
    unique_paths = list({c.citation.path for c in candidates})
    cache.preload_paths(unique_paths)

    active_registry = registry if registry is not None else SymbolRegistry()

    verdicts = [
        verify_citation(candidate.citation, cache, active_registry, max_file_size)
        for candidate in candidates
    ]

    valid_indices = [i for i, v in enumerate(verdicts) if v.reason == VerdictReason.OK]
    total = len(verdicts)
    rate = 1.0 if total == 0 else len(valid_indices) / total

    return VerificationReport(
        verdicts=verdicts,
        valid_count=len(valid_indices),
        total_count=total,
        citation_validity_rate=rate,
        valid_candidates=valid_indices,
    )
