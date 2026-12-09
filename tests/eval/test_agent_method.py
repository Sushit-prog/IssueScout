"""Tests for the agent evaluation method wiring in eval/run.py.

Uses a scripted fake LLM client (no network, no live model) against a local
bare repo so the agent path of the eval runner is exercised deterministically.
"""

import json
from pathlib import Path

import pytest

from issuescout.eval.run import build_agent_client, get_agent_results
from issuescout.llm import ConfigError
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
