"""Tests for budget enforcement."""

import threading

import pytest

from issuescout.llm import Budget, BudgetExceeded
from issuescout.llm.types import LLMResponse


def make_response(tokens: int = 10, cost: float = 0.0) -> LLMResponse:
    return LLMResponse(
        text=None,
        tool_calls=[],
        prompt_tokens=tokens,
        completion_tokens=0,
        cost_usd=cost,
        model="test",
        latency_s=0.1,
    )


def test_check_before_blocks_when_calls_exceeded():
    budget = Budget(max_tokens=1000, max_cost_usd=1.0, max_calls=1)
    budget.record(make_response(tokens=1))
    with pytest.raises(BudgetExceeded):
        budget.check_before()


def test_check_before_blocks_when_tokens_would_exceed():
    budget = Budget(max_tokens=100, max_cost_usd=1.0, max_calls=10)
    budget.record(make_response(tokens=90))
    # 90 + 20 estimated > 100
    with pytest.raises(BudgetExceeded):
        budget.check_before(estimated_prompt_tokens=20)
    # 90 + 5 estimated <= 100, passes
    budget.check_before(estimated_prompt_tokens=5)


def test_check_before_blocks_when_cost_exceeded():
    budget = Budget(max_tokens=1000, max_cost_usd=0.10, max_calls=10)
    budget.record(make_response(tokens=1, cost=0.10))
    with pytest.raises(BudgetExceeded):
        budget.check_before()


def test_record_updates_totals():
    budget = Budget(max_tokens=1000, max_cost_usd=1.0, max_calls=10)
    budget.record(make_response(tokens=30, cost=0.01))
    budget.record(make_response(tokens=20, cost=0.02))

    snap = budget.snapshot()
    assert snap.tokens_used == 50
    assert snap.calls == 2
    assert snap.cost_usd == 0.03
    assert snap.tokens_remaining == 950
    assert snap.calls_remaining == 8


def test_record_raises_when_tokens_exceeded():
    budget = Budget(max_tokens=100, max_cost_usd=1.0, max_calls=10)
    with pytest.raises(BudgetExceeded):
        budget.record(make_response(tokens=101))


def test_remaining():
    budget = Budget(max_tokens=1000, max_cost_usd=1.0, max_calls=10)
    budget.record(make_response(tokens=100, cost=0.1))
    rem = budget.remaining()
    assert rem["tokens"] == 900
    assert rem["calls"] == 9
    assert abs(rem["cost_usd"] - 0.9) < 1e-9


def test_concurrent_calls_thread_safe():
    budget = Budget(max_tokens=100_000, max_cost_usd=10.0, max_calls=500)
    errors: list[Exception] = []

    def worker():
        try:
            for _ in range(50):
                budget.record(make_response(tokens=10))
        except Exception as e:  # pragma: no cover
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    snap = budget.snapshot()
    assert snap.calls == 200
    assert snap.tokens_used == 2000


def test_replayed_response_does_not_raise_when_budget_exceeded():
    budget = Budget(max_tokens=100, max_cost_usd=0.1, max_calls=2)
    budget.record(make_response(tokens=100, cost=0.1))
    # Regular record would now raise; replayed must not.
    budget.record_replayed(make_response(tokens=50, cost=0.05))

    snap = budget.snapshot()
    assert snap.calls == 2
    assert snap.tokens_used == 150
    assert abs(snap.cost_usd - 0.15) < 1e-9


def test_unpriced_cost_none_still_enforces_tokens():
    resp = make_response(tokens=30, cost=0.0)
    budget = Budget(max_tokens=100, max_cost_usd=0.1, max_calls=10)
    budget.record(resp)
    # cost stays 0.0, cap never triggers on cost
    snap = budget.snapshot()
    assert snap.cost_usd == 0.0
    # tokens cap still enforced
    with pytest.raises(BudgetExceeded):
        budget.record(make_response(tokens=200))
