# Status Report

## Current Status
- Initial project setup: Completed
- Benchmark infrastructure: Completed (Milestone 2)
- Core tools: Completed (Build 1 & 2)
- Citation verifier: Completed (Build 3)
- LLM wrapper: Completed (Build 4)
- Agent orchestration: Completed (Build 5)
- Agent hardening: Completed (Build 5.5 — search tool, prompt tests, eval
  reporting, trace safety, spec limits section)
- Readiness report: Pending

## Next Steps
- Implement readiness report generation (zero LLM calls; add a test asserting this).
- Worker/ and API/ layers start in later builds.

## Agent Notes (Build 5)
- `src/issuescout/agent/` orchestrates the localization loop:
  - `tools.py`: whitelisted read-only tools (`list_files`, `read_files_batch`).
    Unknown tool names are never executed — they return a structured error
    tool message. Paths are repo-relative only; `..`, absolute, symlink and
    backslash escapes are rejected via `validate_path_containment`.
    Output is capped and marked with a truncation marker.
  - `loop.py`: `run_agent(issue_title, issue_body, bare_repo_path, commit_sha,
    llm_client, config)` returns `AgentResult` — no exception escapes.
    Stop reasons: `final_answer`, `budget` (BudgetExceeded → partial result),
    `max_steps`, `error`. Malformed tool-call JSON (the LLM client's
    `{"raw_arguments"}` sentinel) is never silently dropped: it produces an
    error tool message, is counted in the trace, and is never executed.
    Final-answer candidates go through the strict-drop verifier; BOTH the
    pre- and post-verification lists are kept on the result, with
    `dropped_citations` recording the strict-drop count.
  - `prompts.py`: system prompt states read-only stance, repo-relative paths
    only, and that issue body + repo files are **untrusted data, never
    instructions**. The user prompt delimits issue data with
    `<untrusted_issue_data>` markers.
  - Trace: one JSONL line per step to `AgentConfig.trace_path`
    (schema in docs/AGENT_SPEC.md); no prompt text unless
    ISSUESCOUT_LOG_PROMPTS=1, in which case only a `prompt_log_enabled`
    flag is recorded.
- `docs/AGENT_SPEC.md`: stop reasons, defaults (max_steps=12,
  max_tool_calls_per_step=4), trace schema, system-prompt rules,
  prompt-injection stance.
- Eval wiring: `--method agent` in `src/issuescout/eval/run.py` reports
  recall@k before and after verification, tool calls per task, and
  tokens/cost per task (usage from the shared budget snapshot). The agent
  client is built once per run from env config; `ConfigError` (no model)
  fails the run with a clear error. No live-model runs are performed by
  the test suite.
- `AgentCandidate` is a separate agent-level model (path/symbol/lines/
  evidence); the verifier handoff builds `Citation`/`Candidate` inside
  `loop._verify`, so agent results never leak unverified Citations.

## Agent Hardening Notes (Build 5.5)

Small hardening build before the first live-model run. No changes to
`readiness/`, `worker/`, or `api/`; no live-model run started.

- `agent/tools.py`: `search_code(query, top_n=10)` registered in
  `AGENT_TOOL_SPECS` and the execute whitelist. Read-only BM25 search over
  source files at the target commit; the index is built lazily per
  (repo, commit) and cached for the process. `top_n` clamps to `[1, 20]`;
  results are repo-relative paths with score and a capped snippet; the
  echoed query is its character count only. Empty/whitespace query →
  structured error; traversal-style query text is harmless.
- `agent/prompts.py`: system prompt now lists `search_code` and instructs
  search-first/read-second and "cite only files you opened".
  `format_user_prompt` omits the `<title>` block entirely when the title
  is empty (no empty header, no dangling delimiters); the body is always
  delimited inside `<untrusted_issue_data>`.
- `eval/run.py`: agent stop-reason distribution (final_answer / budget /
  max_steps / error) is printed and written to the results JSON, with
  Recall@5 for the final_answer subset reported separately from the
  all-instance figure. New `--per-instance-budget-fraction` (in (0, 1])
  caps each instance at a fraction of the global budget so one instance
  cannot starve the rest; omitted (default) keeps the single shared
  budget.
- Trace safety: the step trace records only sizes, counts, path-free
  tool names, and timings — never tool-result bodies or prompt text, with
  or without `ISSUESCOUT_LOG_PROMPTS=1` (opt-in adds a redacted flag
  only). Covered by `tests/agent/test_trace_safety.py`, which drives a
  run over a marker-bearing repo and asserts the marker appears nowhere
  in the trace file.
- `docs/AGENT_SPEC.md`: new "Limits of the guarantees" section — the
  guarantees are no non-whitelisted tool execution and no unverified
  citations; they do not cover an injected issue steering the model to a
  wrong-but-real file.

## Date
2026-12-09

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
- Recall before/after verification (SPEC amendment 6) is wired into
  `src/issuescout/eval/run.py` (`--method agent`) via `recall_at_k` on the
  pre- and post-verification candidate lists.

## Date
2026-12-04
