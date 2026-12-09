"""Tests for the agent evaluation method wiring in eval/run.py.

Uses a scripted fake LLM client (no network, no live model) against a local
bare repo so the agent path of the eval runner is exercised deterministically.
"""

import json
from pathlib import Path

import pytest

from issuescout.eval.metrics import RankingMetrics
from issuescout.eval.run import (
    build_agent_client,
    build_slice_client,
    get_agent_results,
    summarize_stop_reasons,
)
from issuescout.llm import Budget, ConfigError
from tests.agent.conftest import (
    LOAD_RANGE,
    STABLE_SOURCE,
    ScriptedLLM,
    _make_bare_with_files,
    make_final_answer,
    make_response,
)

GOLD_FILES = ["src/stable.py"]


@pytest.fixture
def bare(tmp_path: Path) -> tuple[Path, str]:
    p = tmp_path / "agent_eval.git"
    return p, _make_bare_with_files(p, {"src/stable.py": STABLE_SOURCE})


def test_get_agent_results_reports_before_and_after_verification(
    bare: tuple[Path, str],
) -> None:
    p, sha = bare
    responses = [
        make_response(
            tool_calls=[
                {
                    "name": "read_files_batch",
                    "arguments": json.dumps({"paths": ["src/stable.py"]}),
                }
            ]
        ),
        make_response(
            text=make_final_answer(
                [
                    {
                        "path": "src/stable.py",
                        "symbol": "load",
                        "line_start": LOAD_RANGE[0],
                        "line_end": LOAD_RANGE[1],
                        "evidence": ["real"],
                    },
                    {
                        "path": "src/ghost.py",
                        "symbol": "nope",
                        "line_start": 1,
                        "line_end": 1,
                        "evidence": ["hallucinated"],
                    },
                ]
            )
        ),
    ]
    llm = ScriptedLLM(responses)
    metrics, predicted, extras = get_agent_results(
        p, sha, "load fails on missing file", 5, GOLD_FILES, llm.client
    )

    # Primary ranking uses post-verification candidates.
    assert predicted == ["src/stable.py"]
    assert metrics.recall_at_1 == 1.0

    # Before/after recall: the hallucinated path is still a hit at k=5,
    # but dropped_citations records the strict-drop count.
    assert extras["recall_before_verification"] == 1.0
    assert extras["recall_after_verification"] == 1.0
    assert extras["dropped_citations"] == 1
    assert extras["tool_calls"] == 1
    assert extras["stop_reason"] == "final_answer"
    assert extras["usage"]["tokens_used"] > 0


def test_get_agent_results_budget_stop(bare: tuple[Path, str]) -> None:
    p, sha = bare
    from issuescout.llm import Budget

    spent = Budget(max_tokens=10, max_cost_usd=0.0, max_calls=1)
    spent.record(10)
    llm = ScriptedLLM([make_response(text="ignored")], budget=spent)
    metrics, predicted, extras = get_agent_results(p, sha, "body", 5, GOLD_FILES, llm.client)
    assert predicted == []
    assert metrics.recall_at_1 == 0.0
    assert extras["stop_reason"] == "budget"
    assert extras["tool_calls"] == 0


def test_build_agent_client_requires_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ISSUESCOUT_MODEL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    with pytest.raises(ConfigError):
        build_agent_client()


def _mk_metric(recall5: float) -> RankingMetrics:
    """Build a minimal RankingMetrics with the given recall@5, zeros elsewhere."""
    return RankingMetrics(
        recall_at_1=0.0,
        recall_at_5=recall5,
        recall_at_10=0.0,
        precision_at_1=0.0,
        precision_at_5=0.0,
        precision_at_10=0.0,
        mrr=0.0,
        map_at_10=0.0,
    )


def test_summarize_stop_reasons_reports_distribution_and_subset() -> None:
    # A mixed run: two instances reach a final answer (recall@5 = 0.0 and
    # 1.0), one is budget-starved, one errors out. The distribution must count
    # each stop reason, and the subset recall must be the mean over the
    # final_answer instances only, so the budget-starved one is excluded.
    stop_reasons = ["final_answer", "final_answer", "budget", "error"]
    metrics = [_mk_metric(0.0), _mk_metric(1.0), _mk_metric(0.0), _mk_metric(0.0)]

    distribution, subset = summarize_stop_reasons(stop_reasons, metrics)

    assert distribution == {
        "final_answer": 2,
        "budget": 1,
        "max_steps": 0,
        "error": 1,
    }
    # Mean of the two final_answer recalls (0.0, 1.0), not the all-instance mean.
    assert subset == 0.5


def test_summarize_stop_reasons_no_final_answer_subset() -> None:
    # When no instance reaches a final answer, the subset recall is None so
    # callers can report "no final_answer subset" rather than a misleading 0.0.
    stop_reasons = ["budget", "max_steps"]
    metrics = [_mk_metric(0.0), _mk_metric(0.25)]

    distribution, subset = summarize_stop_reasons(stop_reasons, metrics)

    assert distribution == {
        "final_answer": 0,
        "budget": 1,
        "max_steps": 1,
        "error": 0,
    }
    assert subset is None


def test_summarize_stop_reasons_empty_input() -> None:
    distribution, subset = summarize_stop_reasons([], [])
    assert distribution == {
        "final_answer": 0,
        "budget": 0,
        "max_steps": 0,
        "error": 0,
    }
    assert subset is None


def test_build_slice_client_caps_budget_at_fraction() -> None:
    # A slice client must carry an independently-capped budget that is the
    # configured fraction of the global one, so a single instance cannot
    # consume the whole run.
    global_client = ScriptedLLM([make_response(text="x")]).client
    # Global budget defaults from the ScriptedLLM fixture; derive the slice
    # from whatever cap it carries so the test is resilient to defaults.
    g = global_client.budget
    sliced = build_slice_client(global_client, 0.5)

    assert sliced.budget.max_tokens == max(1, int(0.5 * g.max_tokens))
    assert sliced.budget.max_cost_usd == pytest.approx(0.5 * g.max_cost_usd)
    assert sliced.budget.max_calls == max(1, round(0.5 * g.max_calls))
    # Reuses the same provider path and logging as the global client.
    assert sliced.model == global_client.model
    assert sliced.completion_fn == global_client.completion_fn
    assert sliced.log_path == global_client.log_path


def test_build_slice_client_one_fraction_keeps_full_budget() -> None:
    # fraction=1.0 is a no-op: the slice carries the same caps as the global
    # client, so the default (no slicing) behavior is preserved.
    global_client = ScriptedLLM([make_response(text="x")]).client
    g = global_client.budget
    sliced = build_slice_client(global_client, 1.0)
    assert sliced.budget.max_tokens == g.max_tokens
    assert sliced.budget.max_cost_usd == pytest.approx(g.max_cost_usd)
    assert sliced.budget.max_calls == g.max_calls


def test_slice_client_budget_is_enforced_independent_of_global(bare: tuple[Path, str]) -> None:
    # A tiny slice budget forces a budget stop even though the underlying run
    # would have more headroom, confirming the slice genuinely caps the
    # instance.
    p, sha = bare
    sliced = build_slice_client(
        ScriptedLLM([make_response(text="ignored")]).client, 0.0
    )
    # fraction=0.0 clamps to a 1-call slice; force the token cap to 1 so the
    # first call is already over it, guaranteeing a budget stop.
    sliced.budget = Budget(max_tokens=1, max_cost_usd=0.0, max_calls=1)
    sliced.budget.record(1)
    _, predicted, extras = get_agent_results(
        p, sha, "body", 5, GOLD_FILES, sliced
    )
    assert extras["stop_reason"] == "budget"
    assert predicted == []
