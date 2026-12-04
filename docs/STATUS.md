# Status Report

## Current Status
- Initial project setup: Completed
- Benchmark infrastructure: Completed (Milestone 2)
- Core tools: Completed (Build 1 & 2)
- Readiness report: Pending
- Verifier: Completed
- Agent orchestration: Pending

## Next Steps
- Implement readiness report generation.
- Implement agent orchestration.

## Verifier Notes
- `src/issuescout/verifier/` verifies citations against git objects at the cited
  commit (batched `git ls-tree -z -l` + cached `git cat-file` blob reads), never
  the working tree. Zero LLM imports; fully deterministic; read-only.
- Policy: strict drop — candidates with any failing citation are excluded from
  `valid_candidates`; the report carries per-citation verdicts (9-value
  `VerdictReason` enum, incl. `SYMBOL_RANGE_MISMATCH` and
  `UNSUPPORTED_LANGUAGE`) and an aggregate citation validity rate.
- Symbols: tree-sitter (Python registered by default; `SymbolRegistry` is
  pluggable by extension). Qualified names are extracted; a bare-name citation
  passes if it matches any qualified or bare name, a qualified citation must
  match exactly. Nested definitions count; decorated ranges include decorators.
- `verify_localization` raises `ValueError` if any citation's `commit_sha`
  differs from the verification commit (caller bug, not a verdict reason).
- Recall before/after verification (SPEC amendment 6) will be wired into
  `src/issuescout/eval/metrics.py` (`recall_at_k`) when the agent exists.

## Date
2026-12-04
