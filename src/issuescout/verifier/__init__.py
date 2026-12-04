"""Citation and symbol verification.

Deterministic, zero-LLM verification of citations against git objects
at the cited commit. Public API:

- :func:`verify_localization` — verify a LocalizationResult and produce
  a VerificationReport with per-citation verdicts.
- :func:`verify_citation` — verify a single citation against a
  preloaded :class:`GitObjectCache`.
- :class:`GitObjectCache` / :class:`GitTreeEntry` — batched
  ``git ls-tree``/``git cat-file`` lookups with per-run caching.
- :class:`SymbolRegistry` / :class:`PythonSymbolExtractor` — pluggable
  tree-sitter symbol extraction layer.
"""

from issuescout.verifier.git_objects import GitObjectCache, GitTreeEntry
from issuescout.verifier.symbols import (
    ExtractedSymbol,
    PythonSymbolExtractor,
    SymbolExtractor,
    SymbolRegistry,
)
from issuescout.verifier.verifier import verify_citation, verify_localization

__all__ = [
    "GitObjectCache",
    "GitTreeEntry",
    "ExtractedSymbol",
    "PythonSymbolExtractor",
    "SymbolExtractor",
    "SymbolRegistry",
    "verify_citation",
    "verify_localization",
]
