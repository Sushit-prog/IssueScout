# Status Report

## Current Status
- Initial project setup: Completed
- Benchmark infrastructure: Completed (Milestone 2)
- Core tools: Completed (Build 1 & 2)
- Citation verifier: Completed (Build 3)
- LLM wrapper: Completed (Build 4)
- Readiness report: Pending
- Agent orchestration: Pending

## Next Steps
- Implement agent orchestration (explore loop using llm/ + tools/, emit verified LocalizationResult).
- Implement readiness report generation.

## LLM Wrapper Notes
- `src/issuescout/llm/` is the ONLY place litellm is imported (enforced by
  `tests/test_network_isolation.py`).
- `types.py`: frozen Pydantic boundary models — `Message`, `ToolSpec`, `ToolCall`,
  `LLMRequest`, `LLMResponse` (text, tool_calls, prompt/completion tokens, cost_usd,
  model, latency_s).
- `budget.py`: thread-safe `Budget` (max_tokens, max_cost_usd, max_calls).
  `check_before(estimated_prompt_tokens)` raises `BudgetExceeded` pre-call;
  `record()` updates totals post-call; every attempt (incl. retries) counts
  toward max_calls. Exposes `remaining()` and `snapshot()`.
- `client.py`: `LLMClient(model, budget, log_path, completion_fn, replay)`.
  `completion_fn` defaults to `litellm.completion` (the injection point for tests).
  Parses tool calls, normalizes usage/cost, retries only rate-limit/transient
  errors with exponential backoff + jitter; never retries auth/bad-request.
  Model/budget from env (ISSUESCOUT_MODEL, RUN_TOKEN_BUDGET, RUN_COST_BUDGET_USD).
- `log.py`: JSONL call log (timestamp, model, hashed request id, tokens, cost,
  latency, retry count, outcome). No prompt text unless ISSUESCOUT_LOG_PROMPTS=1;
  keys are always redacted.
- `replay.py`: `ReplayManager` cassettes with `CassetteMode` live/record/replay.
  Key = stable hash of the normalized request; a replay miss raises `CassetteMiss`
  and never falls through to live — this is what makes the agent loop testable.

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
