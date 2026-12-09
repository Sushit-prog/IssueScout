"""Tests for cassette replay."""

import pytest

from issuescout.llm import (
    Budget,
    CassetteMiss,
    CassetteMode,
    LLMClient,
    LLMRequest,
    Message,
    ReplayManager,
    compute_request_hash,
)
from issuescout.llm.types import LLMResponse
from tests.llm.conftest import make_fake_completion_response


def make_request(text: str = "hello") -> LLMRequest:
    return LLMRequest(messages=[Message(role="user", content=text)])


def make_response(text: str = "hi") -> LLMResponse:
    return LLMResponse(
        text=text,
        tool_calls=[],
        prompt_tokens=10,
        completion_tokens=5,
        cost_usd=0.001,
        model="test-model",
        latency_s=0.2,
    )


def test_record_then_replay_round_trips(tmp_path):
    cassette = tmp_path / "cassette.json"
    recorder = ReplayManager(mode=CassetteMode.RECORD, path=cassette)
    client = LLMClient(
        model="test-model",
        budget=Budget(max_tokens=1000, max_cost_usd=10.0, max_calls=10),
        completion_fn=lambda **kw: make_fake_completion_response(text="from live"),
        replay=recorder,
    )

    req = make_request("the query")
    client.complete(req)

    assert cassette.exists()

    # Now replay against a live fn that would fail if called.
    def boom(**kwargs):
        raise AssertionError("live completion_fn must not be called in replay mode")

    replayer = ReplayManager(mode=CassetteMode.REPLAY, path=cassette)
    replay_client = LLMClient(
        model="test-model",
        budget=Budget(max_tokens=1000, max_cost_usd=10.0, max_calls=10),
        completion_fn=boom,
        replay=replayer,
    )

    resp = replay_client.complete(req)
    assert resp.text == "from live"


def test_replay_miss_raises_cassette_miss(tmp_path):
    cassette = tmp_path / "cassette.json"
    cassette.write_text("{}")
    replayer = ReplayManager(mode=CassetteMode.REPLAY, path=cassette)
    replayer._cassette = {}  # empty cassette

    client = LLMClient(
        model="test-model",
        budget=Budget(max_tokens=1000, max_cost_usd=10.0, max_calls=10),
        completion_fn=lambda **kw: make_fake_completion_response(),
        replay=replayer,
    )

    with pytest.raises(CassetteMiss):
        client.complete(make_request("unknown query"))


def test_replay_miss_does_not_fall_through_to_live(tmp_path):
    cassette = tmp_path / "cassette.json"
    cassette.write_text("{}")
    replayer = ReplayManager(mode=CassetteMode.REPLAY, path=cassette)
    replayer._cassette = {}

    def boom(**kwargs):
        raise AssertionError("must never fall through to live on replay miss")

    client = LLMClient(
        model="test-model",
        budget=Budget(max_tokens=1000, max_cost_usd=10.0, max_calls=10),
        completion_fn=boom,
        replay=replayer,
    )

    with pytest.raises(CassetteMiss):
        client.complete(make_request("unknown"))


def test_replay_missing_cassette_file_raises(tmp_path):
    missing = tmp_path / "does_not_exist.json"
    with pytest.raises(CassetteMiss):
        ReplayManager(mode=CassetteMode.REPLAY, path=missing)


def test_live_mode_ignores_cassette(tmp_path):
    cassette = tmp_path / "cassette.json"
    mgr = ReplayManager(mode=CassetteMode.LIVE, path=cassette)
    resp = mgr.get(make_request("x"))
    assert resp is None


def test_hash_independent_of_volatile_checkout_paths():
    a = LLMRequest(
        messages=[
            Message(role="user", content="find the bug"),
            Message(
                role="tool",
                content="match at /tmp/pytest-of-user/pytest-1/checkout-a/src/foo.py:42",
            ),
        ]
    )
    b = LLMRequest(
        messages=[
            Message(role="user", content="find the bug"),
            Message(
                role="tool",
                content="match at /tmp/pytest-of-user/pytest-2/checkout-b/src/foo.py:42",
            ),
        ]
    )
    assert compute_request_hash(a) == compute_request_hash(b)


def test_hash_stable_for_identical_requests():
    a = make_request("q")
    b = make_request("q")
    assert compute_request_hash(a) == compute_request_hash(b)
    assert compute_request_hash(a) != compute_request_hash(make_request("other"))


def test_replayed_call_counts_in_budget_without_raising(tmp_path):
    cassette = tmp_path / "cassette.json"
    req = make_request("q")
    recorder = ReplayManager(mode=CassetteMode.RECORD, path=cassette)
    live_client = LLMClient(
        model="test-model",
        budget=Budget(max_tokens=100_000, max_cost_usd=100.0, max_calls=100),
        completion_fn=lambda **kw: make_fake_completion_response(
            text="hi", prompt_tokens=10, completion_tokens=5, cost_usd=0.001
        ),
        replay=recorder,
    )
    live_client.complete(req)

    # A budget that is already exhausted: a replayed call must not raise.
    tight_budget = Budget(max_tokens=50, max_cost_usd=0.001, max_calls=1)
    replayer = ReplayManager(mode=CassetteMode.REPLAY, path=cassette)
    replay_client = LLMClient(
        model="test-model",
        budget=tight_budget,
        completion_fn=lambda **kw: None,
        replay=replayer,
    )
    resp = replay_client.complete(req)

    assert resp.text == "hi"
    snap = tight_budget.snapshot()
    assert snap.calls == 1
    assert snap.tokens_used == 15
    assert snap.cost_usd == 0.001


def test_identical_requests_get_same_cassette_entry(tmp_path):
    cassette = tmp_path / "cassette.json"
    recorder = ReplayManager(mode=CassetteMode.RECORD, path=cassette)
    client = LLMClient(
        model="test-model",
        budget=Budget(max_tokens=1000, max_cost_usd=10.0, max_calls=10),
        completion_fn=lambda **kw: make_fake_completion_response(text="resp"),
        replay=recorder,
    )
    client.complete(make_request("same"))
    client.complete(make_request("same"))

    assert len(recorder._cassette) == 1
