"""Tests for LLM data models."""

import pytest
from pydantic import ValidationError

from issuescout.llm import LLMRequest, LLMResponse, Message, ToolCall, ToolSpec


def test_message_to_dict_with_content():
    msg = Message(role="user", content="hello")
    assert msg.to_dict() == {"role": "user", "content": "hello"}


def test_message_to_dict_with_tool_calls():
    tc = ToolCall(id="c1", name="read_file", args={"path": "a.py"})
    msg = Message(role="assistant", content=None, tool_calls=[tc])
    d = msg.to_dict()
    assert d["role"] == "assistant"
    assert d["tool_calls"][0]["function"]["name"] == "read_file"
    assert d["tool_calls"][0]["function"]["arguments"] == {"path": "a.py"}


def test_message_to_dict_with_tool_call_id():
    msg = Message(role="tool", content="result", tool_call_id="c1")
    d = msg.to_dict()
    assert d["tool_call_id"] == "c1"
    assert d["content"] == "result"


def test_tool_spec_to_dict():
    spec = ToolSpec(
        name="search",
        description="Search files",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
    )
    d = spec.to_dict()
    assert d["type"] == "function"
    assert d["function"]["name"] == "search"
    assert "properties" in d["function"]["parameters"]


def test_llm_request_frozen():
    req = LLMRequest(messages=[Message(role="user", content="x")])
    with pytest.raises(ValidationError):
        req.messages = []  # type: ignore[misc]


def test_llm_response_frozen():
    resp = LLMResponse(
        text="hi",
        prompt_tokens=1,
        completion_tokens=1,
        cost_usd=0.0,
        model="test",
        latency_s=0.1,
    )
    with pytest.raises(ValidationError):
        resp.text = "changed"  # type: ignore[misc]


def test_llm_request_defaults():
    req = LLMRequest(messages=[Message(role="user", content="x")])
    assert req.temperature == 0.0
    assert req.tools is None
    assert req.model is None


def test_tool_call_defaults():
    tc = ToolCall(name="fn")
    assert tc.id == ""
    assert tc.args == {}
