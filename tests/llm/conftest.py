"""Shared fixtures for LLM tests."""

import json
from typing import Any
from unittest.mock import MagicMock

import pytest


def make_fake_completion_response(
    text: str = "hello",
    tool_calls: list[dict[str, Any]] | None = None,
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
    cost_usd: float = 0.0,
) -> MagicMock:
    """Build a mock LiteLLM-style completion response object."""
    res = MagicMock()

    if tool_calls is None:
        message = MagicMock()
        message.content = text
        message.tool_calls = []
    else:
        message = MagicMock()
        message.content = text
        tool_call_objs = []
        for tc in tool_calls:
            fn = MagicMock()
            fn.name = tc.get("name", "")
            fn.arguments = tc.get("arguments", "{}")
            tco = MagicMock()
            tco.id = tc.get("id", "call_1")
            tco.function = fn
            tool_call_objs.append(tco)
        message.tool_calls = tool_call_objs

    choice = MagicMock()
    choice.message = message

    usage = MagicMock()
    usage.prompt_tokens = prompt_tokens
    usage.completion_tokens = completion_tokens

    res.choices = [choice]
    res.usage = usage
    res._cost = cost_usd
    return res


def make_fake_completion_dict(
    text: str = "hello",
    tool_calls: list[dict[str, Any]] | None = None,
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
    cost_usd: float = 0.0,
) -> dict[str, Any]:
    """Build a dict-style completion response."""
    message: dict[str, Any] = {"content": text}
    if tool_calls is not None:
        message["tool_calls"] = []
        for tc in tool_calls:
            message["tool_calls"].append(
                {
                    "id": tc.get("id", "call_1"),
                    "type": "function",
                    "function": {
                        "name": tc.get("name", ""),
                        "arguments": tc.get("arguments", "{}"),
                    },
                }
            )
    return {
        "choices": [{"message": message}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        },
        "cost_usd": cost_usd,
    }


@pytest.fixture
def fake_completion_response():
    """Fixture returning the factory for mock completion responses."""
    return make_fake_completion_response


@pytest.fixture
def fake_completion_dict():
    """Fixture returning the factory for dict-style mock completion responses."""
    return make_fake_completion_dict
