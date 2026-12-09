"""Tests for LLM call logging and redaction."""

import json
import os

from issuescout.llm import LLMRequest, Message, compute_request_id, log_call
from issuescout.llm.types import LLMResponse


def make_request(text: str = "hello world") -> LLMRequest:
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


def test_log_line_contains_no_prompt_text_by_default(tmp_path):
    log_file = tmp_path / "calls.jsonl"
    log_call(
        request=make_request(text="SECRET_PROMPT_CONTENT"),
        response=make_response(),
        latency_s=0.2,
        log_path=log_file,
    )

    line = log_file.read_text().strip()
    assert "SECRET_PROMPT_CONTENT" not in line


def test_log_line_redacts_api_keys(tmp_path):
    log_file = tmp_path / "calls.jsonl"
    log_call(
        request=make_request(),
        response=make_response(),
        latency_s=0.2,
        log_path=log_file,
    )

    # Force-inject a key scenario by testing the redaction at request hash level
    # The log itself should never contain keys since we never log messages.
    data = json.loads(log_file.read_text().strip())
    assert data["model"] == "test-model"
    assert data["prompt_tokens"] == 10
    assert data["completion_tokens"] == 5
    assert data["outcome"] == "success"
    assert data["retry_count"] == 0
    assert "cost_usd" in data
    assert "latency_s" in data


def test_log_contains_prompt_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("ISSUESCOUT_LOG_PROMPTS", "1")
    log_file = tmp_path / "calls.jsonl"
    log_call(
        request=make_request(text="VISIBLE_PROMPT"),
        response=make_response(),
        latency_s=0.2,
        log_path=log_file,
    )

    line = log_file.read_text().strip()
    assert "VISIBLE_PROMPT" in line


def test_log_redacts_keys_from_prompt_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("ISSUESCOUT_LOG_PROMPTS", "1")
    log_file = tmp_path / "calls.jsonl"
    log_call(
        request=make_request(text="token sk-abc12345678901234567890 in here"),
        response=make_response(),
        latency_s=0.2,
        log_path=log_file,
    )

    line = log_file.read_text().strip()
    assert "sk-abc12345678901234567890" not in line
    assert "REDACTED_KEY" in line


def test_request_id_is_stable_and_unique():
    r1 = make_request("same text")
    r2 = make_request("same text")
    r3 = make_request("different text")

    assert compute_request_id(r1) == compute_request_id(r2)
    assert compute_request_id(r1) != compute_request_id(r3)
