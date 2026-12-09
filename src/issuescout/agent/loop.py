"""Agent localization loop.

Orchestrates a tool-calling LLM loop that localizes a GitHub issue to source
candidates against a bare repo at a fixed commit. LLM traffic goes through
``issuescout.llm``; repo access goes through read-only tools; citations are
verified with the strict-drop ``issuescout.verifier`` pipeline.
"""

import json
import logging
import os
from pathlib import Path
from typing import Any

from issuescout.agent.prompts import SYSTEM_PROMPT, format_user_prompt
from issuescout.agent.tools import AGENT_TOOL_SPECS, execute_tool
from issuescout.agent.types import AgentCandidate, AgentConfig, AgentResult, AgentStep
from issuescout.llm import LLMClient, LLMRequest, Message
from issuescout.llm.budget import BudgetExceeded
from issuescout.llm.client import CostAbortError
from issuescout.models.citation import Citation
from issuescout.models.localization import LocalizationResult
from issuescout.verifier import verify_localization

logger = logging.getLogger(__name__)


def _usage(llm_client: LLMClient) -> dict[str, float | int]:
    """Return the budget snapshot as a flat usage dict."""
    snap = llm_client.budget.snapshot()
    return {
        "tokens_used": snap.tokens_used,
        "cost_usd": snap.cost_usd,
        "calls": snap.calls,
    }


def _extract_json_payload(text: str) -> str:
    """Strip markdown code fences and return the raw JSON payload string."""
    content = text or ""
    if "```json" in content:
        content = content.split("```json", 1)[1].split("```", 1)[0]
    elif "```" in content:
        content = content.split("```", 1)[1].split("```", 1)[0]
    return content.strip()


def _parse_candidates(payload: str) -> list[AgentCandidate]:
    """Parse the final-answer JSON payload into AgentCandidate objects.

    Raises ValueError/KeyError on malformed structure so the caller can
    decide whether to recover.
    """
    data = json.loads(payload)
    if not isinstance(data, dict):
        raise ValueError("Final answer must be a JSON object with a 'candidates' list.")
    raw = data.get("candidates")
    if not isinstance(raw, list):
        raise ValueError("'candidates' must be a list.")

    candidates: list[AgentCandidate] = []
    for rc in raw:
        if not isinstance(rc, dict):
            raise ValueError("Each candidate must be a JSON object.")
        candidates.append(
            AgentCandidate(
                path=str(rc.get("path", "")),
                symbol=rc.get("symbol"),
                line_start=int(rc.get("line_start", 1)),
                line_end=int(rc.get("line_end", 1)),
                evidence=[str(e) for e in rc.get("evidence", [])],
            )
        )
    return candidates


def _to_citation(cand: AgentCandidate, commit_sha: str) -> Citation:
    rationale = " ".join(cand.evidence) if cand.evidence else "Model cited candidate"
    return Citation(
        path=cand.path,
        symbol=cand.symbol,
        line_start=cand.line_start,
        line_end=cand.line_end,
        commit_sha=commit_sha,
        rationale=rationale,
    )


def _verify(
    pre: list[AgentCandidate], bare_repo_path: Path, commit_sha: str
) -> tuple[list[AgentCandidate], int]:
    """Run strict-drop verification, returning (post, dropped_count)."""
    from issuescout.models.candidate import Candidate

    candidates = [
        Candidate(citation=_to_citation(c, commit_sha), score=1.0, evidence=c.evidence) for c in pre
    ]
    result = LocalizationResult(candidates=candidates, trace_id="agent")
    report = verify_localization(result, bare_repo_path, commit_sha)
    post = [pre[i] for i in report.valid_candidates]
    return post, len(pre) - len(post)


def _tool_output_has_error(output: str) -> bool:
    """Return True if a tool output JSON payload signals an error.

    A top-level ``error`` key (unknown tool, repo error, malformed args) or a
    non-empty per-path ``errors`` map (read_files_batch partial rejection)
    both count as errors.
    """
    try:
        data = json.loads(output)
    except json.JSONDecodeError:
        return True
    if not isinstance(data, dict):
        return False
    if data.get("error"):
        return True
    errors = data.get("errors")
    return bool(errors)


def _trace_log_enabled() -> bool:
    return os.environ.get("ISSUESCOUT_LOG_PROMPTS") == "1"


def _write_trace(cfg: AgentConfig, step: AgentStep) -> None:
    """Append one JSONL line per step to cfg.trace_path (no-op if unset).

    No prompt or tool-output text is logged unless ISSUESCOUT_LOG_PROMPTS=1;
    even then, only a redacted flag is recorded, never raw secrets.
    """
    if not cfg.trace_path:
        return
    entry: dict[str, Any] = {
        "step": step.index,
        "outcome": step.outcome,
        "tool_calls": step.tool_calls,
        "skipped_tool_calls": step.skipped_tool_calls,
        "tool_errors": step.tool_errors,
        "prompt_tokens": step.prompt_tokens,
        "completion_tokens": step.completion_tokens,
        "cost_usd": step.cost_usd,
        "latency_s": step.latency_s,
    }
    if _trace_log_enabled():
        entry["prompt_log_enabled"] = True
    cfg.trace_path.parent.mkdir(parents=True, exist_ok=True)
    with cfg.trace_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def run_agent(
    issue_title: str,
    issue_body: str,
    bare_repo_path: Path,
    commit_sha: str,
    llm_client: LLMClient,
    config: AgentConfig | None = None,
) -> AgentResult:
    """Execute the agent localization loop and return an AgentResult.

    Args:
        issue_title: Issue title (untrusted data).
        issue_body: Issue body (untrusted data).
        bare_repo_path: Path to the bare git repository.
        commit_sha: The commit to localize against.
        llm_client: Budget-enforced LLM client.
        config: Agent configuration (defaults applied if None).

    Returns:
        AgentResult carrying both pre- and post-verification candidates, the
        step trace, stop reason, and usage. No exception escapes the loop.
    """
    cfg = config or AgentConfig()
    steps: list[AgentStep] = []
    messages: list[Message] = [
        Message(role="system", content=SYSTEM_PROMPT),
        Message(role="user", content=format_user_prompt(issue_title, issue_body)),
    ]

    def _finish(stop_reason: str, steps_so_far: list[AgentStep]) -> AgentResult:
        return AgentResult(
            stop_reason=stop_reason,
            steps=steps_so_far,
            usage=_usage(llm_client),
        )

    for step_index in range(cfg.max_steps):
        # 1. Complete
        try:
            resp = llm_client.complete(
                LLMRequest(messages=messages, tools=AGENT_TOOL_SPECS, model=None)
            )
        except BudgetExceeded:
            return _finish("budget", steps)
        except CostAbortError:
            # A paid response with zero-cost enforcement on must abort the
            # whole run, not just this instance — let it escape the loop so
            # the eval runner can stop the run rather than keep spending.
            raise
        except Exception:
            logger.exception("LLM call failed during agent loop")
            return _finish("error", steps)

        # 2. Final answer (no tool calls)
        if not resp.tool_calls:
            payload = _extract_json_payload(resp.text or "")
            try:
                pre = _parse_candidates(payload)
                post, dropped = _verify(pre, bare_repo_path, commit_sha)
                step = AgentStep(
                    index=step_index,
                    outcome="final_answer",
                    prompt_tokens=resp.prompt_tokens,
                    completion_tokens=resp.completion_tokens,
                    cost_usd=resp.cost_usd,
                    latency_s=resp.latency_s,
                )
                steps.append(step)
                _write_trace(cfg, step)
                return AgentResult(
                    candidates=post,
                    pre_verification_candidates=pre,
                    stop_reason="final_answer",
                    steps=steps,
                    usage=_usage(llm_client),
                    dropped_citations=dropped,
                )
            except (json.JSONDecodeError, KeyError, ValueError, TypeError):
                # Malformed final answer: not silently dropped. Send an error
                # message back and count it; only terminate if no steps remain.
                step = AgentStep(
                    index=step_index,
                    outcome="error",
                    tool_errors=1,
                    prompt_tokens=resp.prompt_tokens,
                    completion_tokens=resp.completion_tokens,
                    cost_usd=resp.cost_usd,
                    latency_s=resp.latency_s,
                )
                steps.append(step)
                _write_trace(cfg, step)
                if step_index == cfg.max_steps - 1:
                    return _finish("error", steps)
                messages.append(Message(role="assistant", content=resp.text or ""))
                messages.append(
                    Message(
                        role="user",
                        content=(
                            "Your final answer could not be parsed as valid JSON. "
                            "Re-emit exactly the JSON structure defined in the system prompt."
                        ),
                    )
                )
                continue

        # 3. Handle tool calls
        messages.append(Message(role="assistant", content=None, tool_calls=resp.tool_calls))
        tool_call_results: list[dict[str, Any]] = []
        skipped = 0
        errors = 0

        for i, tc in enumerate(resp.tool_calls):
            if i >= cfg.max_tool_calls_per_step:
                skipped += 1
                continue

            # Malformed tool-call JSON is not silently dropped: the LLM client
            # normalizes unparseable argument strings into a
            # {"raw_arguments": ...} sentinel. Detect it, send a structured
            # error tool message back, and never execute the call.
            args = tc.args
            malformed = not isinstance(args, dict) or "raw_arguments" in args
            if malformed:
                errors += 1
                tool_call_results.append(
                    {"name": tc.name, "ok": False, "error": "malformed_arguments"}
                )
                messages.append(
                    Message(
                        role="tool",
                        content=json.dumps(
                            {
                                "error": (
                                    f"Tool '{tc.name}' received malformed arguments "
                                    "(unparseable JSON). Re-emit a valid JSON object."
                                )
                            }
                        ),
                        tool_call_id=tc.id,
                    )
                )
                continue

            output = execute_tool(tc.name, args, bare_repo_path, commit_sha, cfg.max_result_chars)
            ok = not _tool_output_has_error(output)
            if not ok:
                errors += 1
            tool_call_results.append({"name": tc.name, "ok": ok})
            messages.append(Message(role="tool", content=output, tool_call_id=tc.id))

        step = AgentStep(
            index=step_index,
            outcome="tool_calls",
            tool_calls=tool_call_results,
            skipped_tool_calls=skipped,
            tool_errors=errors,
            prompt_tokens=resp.prompt_tokens,
            completion_tokens=resp.completion_tokens,
            cost_usd=resp.cost_usd,
            latency_s=resp.latency_s,
        )
        steps.append(step)
        _write_trace(cfg, step)

    return _finish("max_steps", steps)
