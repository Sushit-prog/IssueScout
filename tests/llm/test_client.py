"""Tests for the LLM client: budget blocking, retries, tool calls, normalization."""

from typing import Any

import pytest

from issuescout.llm import (
    Budget,
    BudgetExceeded,
    CostAbortError,
    LLMClient,
    LLMRequest,
    Message,
)
from tests.llm.conftest import make_fake_completion_dict, make_fake_completion_response


class FakeRateLimitError(Exception):
    """Stand-in for litellm.RateLimitError (status 429)."""

    def __init__(self, message: str = "rate limited") -> None:
        super().__init__(message)
        self.status_code = 429


class FakeAuthError(Exception):
    """Stand-in for litellm.AuthenticationError (status 401)."""

    def __init__(self, message: str = "bad key") -> None:
        super().__init__(message)
        self.status_code = 401


class FakeBadRequestError(Exception):
    """Stand-in for litellm.BadRequestError (status 400)."""

    def __init__(self, message: str = "bad request") -> None:
        super().__init__(message)
        self.status_code = 400


def make_request(text: str = "hello", **kwargs: Any) -> LLMRequest:
    return LLMRequest(messages=[Message(role="user", content=text)], **kwargs)


def make_client(completion_fn: Any, **kwargs: Any) -> LLMClient:
    budget = kwargs.pop("budget", None) or Budget(
        max_tokens=100_000, max_cost_usd=100.0, max_calls=100
    )
    return LLMClient(
        model="test-model",
        budget=budget,
        log_path=kwargs.pop("log_path", None),
        completion_fn=completion_fn,
        **kwargs,
    )


# --- Budget enforcement -----------------------------------------------------


def test_budget_blocks_call_that_would_exceed_tokens():
    calls: list[dict[str, Any]] = []

    def fake(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return make_fake_completion_response(prompt_tokens=50, completion_tokens=0)

    # Pre-fill budget so the next call's estimated prompt tokens would exceed the cap.
    budget = Budget(max_tokens=60, max_cost_usd=10.0, max_calls=10)
    client = make_client(fake, budget=budget)
    client.complete(make_request())  # uses 50 tokens

    # Next call would estimate ~0-1 token prompt but we fill the gap to guarantee
    # the pre-check catches it. Fill tokens manually to 60 via a raw record.
    budget.record(10)  # now at 60 tokens == max; next estimated + 1 token > 60

    with pytest.raises(BudgetExceeded):
        client.complete(make_request())

    # Fake was only invoked for the first (successful) call
    assert len(calls) == 1


def test_budget_blocks_call_that_would_exceed_cost():
    calls: list[dict[str, Any]] = []

    def fake(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return make_fake_completion_response(cost_usd=1.0)

    budget = Budget(max_tokens=100_000, max_cost_usd=1.0, max_calls=10)
    client = make_client(fake, budget=budget)

    # First call succeeds and brings cost to exactly the cap.
    client.complete(make_request())

    # Second call: cost already at cap -> blocked before invoking fake.
    with pytest.raises(BudgetExceeded):
        client.complete(make_request())

    assert len(calls) == 1


def test_budget_blocks_call_that_would_exceed_max_calls():
    calls: list[dict[str, Any]] = []

    def fake(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return make_fake_completion_response()

    budget = Budget(max_tokens=100_000, max_cost_usd=10.0, max_calls=2)
    client = make_client(fake, budget=budget)

    client.complete(make_request())
    client.complete(make_request())

    with pytest.raises(BudgetExceeded):
        client.complete(make_request())

    assert len(calls) == 2


# --- Normalization ----------------------------------------------------------


def test_complete_normalizes_usage_and_text():
    def fake(**kwargs: Any) -> Any:
        return make_fake_completion_response(
            text="the answer", prompt_tokens=11, completion_tokens=7, cost_usd=0.002
        )

    client = make_client(fake)
    resp = client.complete(make_request())

    assert resp.text == "the answer"
    assert resp.prompt_tokens == 11
    assert resp.completion_tokens == 7
    assert resp.cost_usd == 0.002
    assert resp.model == "test-model"
    assert resp.latency_s >= 0.0
    assert resp.tool_calls == []


def test_complete_parses_tool_calls_from_dict_response():
    def fake(**kwargs: Any) -> Any:
        return make_fake_completion_dict(
            text=None,
            tool_calls=[
                {"id": "c1", "name": "read_file", "arguments": '{"path": "src/a.py"}'},
            ],
        )

    client = make_client(fake)
    resp = client.complete(make_request())

    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].name == "read_file"
    assert resp.tool_calls[0].args == {"path": "src/a.py"}
    assert resp.tool_calls[0].id == "c1"


def test_complete_passes_tools_to_completion_fn():
    captured: dict[str, Any] = {}

    def fake(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return make_fake_completion_response()

    from issuescout.llm import ToolSpec

    req = LLMRequest(
        messages=[Message(role="user", content="x")],
        tools=[ToolSpec(name="grep", description="search", parameters={"type": "object"})],
    )
    make_client(fake).complete(req)

    assert captured["tools"][0]["type"] == "function"
    assert captured["tools"][0]["function"]["name"] == "grep"


def test_malformed_tool_call_json_does_not_crash():
    def fake(**kwargs: Any) -> Any:
        return make_fake_completion_dict(
            text=None,
            tool_calls=[{"id": "c1", "name": "grep", "arguments": "{not valid json"}],
        )

    client = make_client(fake)
    resp = client.complete(make_request())

    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].name == "grep"
    assert resp.tool_calls[0].args == {"raw_arguments": "{not valid json"}


def test_tool_call_with_dict_arguments_is_preserved():
    def fake(**kwargs: Any) -> Any:
        return make_fake_completion_dict(
            text=None,
            tool_calls=[{"id": "c1", "name": "grep", "arguments": {"pattern": "x"}}],
        )

    resp = make_client(fake).complete(make_request())
    assert resp.tool_calls[0].args == {"pattern": "x"}


# --- Retries ----------------------------------------------------------------


def test_retry_on_rate_limit_then_success(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    attempts: list[int] = []

    def fake(**kwargs: Any) -> Any:
        attempts.append(1)
        if len(attempts) == 1:
            raise FakeRateLimitError()
        return make_fake_completion_response(text="recovered")

    client = make_client(fake)
    resp = client.complete(make_request())

    assert resp.text == "recovered"
    assert len(attempts) == 2


def test_auth_error_fails_immediately_without_retry(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    attempts: list[int] = []

    def fake(**kwargs: Any) -> Any:
        attempts.append(1)
        raise FakeAuthError()

    client = make_client(fake)

    with pytest.raises(FakeAuthError):
        client.complete(make_request())

    assert len(attempts) == 1, "auth errors must not be retried"


def test_bad_request_error_fails_immediately_without_retry(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    attempts: list[int] = []

    def fake(**kwargs: Any) -> Any:
        attempts.append(1)
        raise FakeBadRequestError()

    client = make_client(fake)

    with pytest.raises(FakeBadRequestError):
        client.complete(make_request())

    assert len(attempts) == 1


def test_retries_count_toward_max_calls(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    attempts: list[int] = []

    def fake(**kwargs: Any) -> Any:
        attempts.append(1)
        raise FakeRateLimitError()

    # max_calls=2: first attempt + one retry fit in budget; the third is blocked.
    budget = Budget(max_tokens=100_000, max_cost_usd=10.0, max_calls=2)
    client = make_client(fake, budget=budget)

    with pytest.raises((FakeRateLimitError, BudgetExceeded)):
        client.complete(make_request())

    assert len(attempts) <= 2
    assert budget.snapshot().calls <= 2


def test_retry_exhaustion_raises_original_error(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    attempts: list[int] = []

    def fake(**kwargs: Any) -> Any:
        attempts.append(1)
        raise FakeRateLimitError()

    client = make_client(fake)

    with pytest.raises(FakeRateLimitError):
        client.complete(make_request())

    # initial attempt + 3 retries
    assert len(attempts) == 4


def test_budget_used_after_successful_call():
    def fake(**kwargs: Any) -> Any:
        return make_fake_completion_response(prompt_tokens=100, completion_tokens=50)

    budget = Budget(max_tokens=1000, max_cost_usd=10.0, max_calls=10)
    client = make_client(fake, budget=budget)
    client.complete(make_request())

    snap = budget.snapshot()
    assert snap.calls == 1
    assert snap.tokens_used == 150


def test_model_config_from_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ISSUESCOUT_MODEL", "env-model")
    client = LLMClient(budget=Budget(), log_path=None, completion_fn=lambda **kw: None)
    assert client.model == "env-model"


def test_model_missing_raises_config_error(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("ISSUESCOUT_MODEL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    from issuescout.llm import ConfigError

    with pytest.raises(ConfigError):
        LLMClient(budget=Budget(), log_path=None, completion_fn=lambda **kw: None)


# --- Rate limiting and zero-cost enforcement (Build 5.6 live-run guards) ----


def test_rate_limit_sleeps_to_maintain_interval(monkeypatch: pytest.MonkeyPatch):
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", lambda s: slept.append(s))

    def fake(**kwargs: Any) -> Any:
        return make_fake_completion_response()

    # Enforce a 10s minimum interval; monkeypatched sleep records the wait.
    client = make_client(fake, rate_limit_min_interval_s=10.0)
    client.complete(make_request())  # first call: no prior timestamp -> no wait
    assert slept == [], "first call should not wait"

    client.complete(make_request())  # second call: must wait the full interval
    assert len(slept) == 1
    assert slept[0] >= 10.0 - 0.5  # perf_counter granularity tolerance


def test_rate_limit_default_disabled(monkeypatch: pytest.MonkeyPatch):
    """Without an interval, back-to-back live calls never wait."""
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", lambda s: slept.append(s))

    def fake(**kwargs: Any) -> Any:
        return make_fake_completion_response()

    client = make_client(fake)
    client.complete(make_request())
    client.complete(make_request())
    assert client._last_call_wall_time is not None
    assert client.rate_limit_min_interval_s is None
    assert slept == []


def test_rate_limit_not_triggered_on_replayed_calls(tmp_path):
    """A replayed response must not reset the live-call timer."""
    from issuescout.llm.replay import CassetteMode, ReplayManager

    cassette = tmp_path / "c.json"

    def fake(**kwargs: Any) -> Any:
        return make_fake_completion_response()

    # Record a response to the cassette (provider is called, timer set here).
    recorder = make_client(fake, replay=ReplayManager(CassetteMode.RECORD, cassette))
    req = make_request()
    recorder.complete(req)
    assert recorder._last_call_wall_time is not None

    # A REPLAY client must serve the identical request from the cassette without
    # calling the provider and without resetting its own live-call timer.
    provider_calls: list[int] = []

    def live_fn(**kwargs: Any) -> Any:
        provider_calls.append(1)
        return make_fake_completion_response()

    player = make_client(
        live_fn,
        replay=ReplayManager(CassetteMode.REPLAY, cassette),
        rate_limit_min_interval_s=10.0,
    )
    player.complete(req)
    assert provider_calls == [], "replay must not call the live provider"
    assert player._last_call_wall_time is None, "replay must not reset the timer"


def test_zero_cost_abort_raises_on_paid_response():
    def fake(**kwargs: Any) -> Any:
        return make_fake_completion_response(cost_usd=0.04)

    client = make_client(fake, enforce_zero_cost=True)
    with pytest.raises(CostAbortError):
        client.complete(make_request())


def test_zero_cost_abort_allows_zero_cost():
    def fake(**kwargs: Any) -> Any:
        return make_fake_completion_response(cost_usd=0.0)

    client = make_client(fake, enforce_zero_cost=True)
    resp = client.complete(make_request())
    assert resp.cost_usd == 0.0


def test_zero_cost_abort_default_off_allows_paid_response():
    def fake(**kwargs: Any) -> Any:
        return make_fake_completion_response(cost_usd=0.04)

    client = make_client(fake)
    resp = client.complete(make_request())
    assert resp.cost_usd == 0.04


def test_rate_limit_429_uses_longer_backoff(monkeypatch: pytest.MonkeyPatch):
    """429 errors back off with a long schedule; transient errors stay short."""
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", lambda s: slept.append(s))
    attempts: list[int] = []

    def fake(**kwargs: Any) -> Any:
        attempts.append(1)
        if len(attempts) == 1:
            raise FakeRateLimitError()
        return make_fake_completion_response()

    client = make_client(fake)
    client.complete(make_request())
    assert len(attempts) == 2
    assert len(slept) == 1
    # 429 first retry backoff should be >= 5.0s (long schedule), not ~0.2s.
    assert slept[0] >= 5.0


def test_transient_error_uses_short_backoff(monkeypatch: pytest.MonkeyPatch):
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", lambda s: slept.append(s))
    attempts: list[int] = []

    class Fake500(Exception):
        def __init__(self) -> None:
            self.status_code = 500

    def fake(**kwargs: Any) -> Any:
        attempts.append(1)
        if len(attempts) == 1:
            raise Fake500()
        return make_fake_completion_response()

    client = make_client(fake)
    client.complete(make_request())
    assert len(slept) == 1
    # Non-429 transient error keeps the short exponential schedule (~0.1-0.15s).
    assert slept[0] < 1.0
