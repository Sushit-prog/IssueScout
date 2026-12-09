"""Trace-safety tests: the JSONL trace must never carry tool-result bodies
or prompt text, only sizes, counts, path lists, and timings.

A repo whose files contain a unique marker string drives an agent run; the
marker must appear nowhere in the trace file, whether or not
ISSUESCOUT_LOG_PROMPTS=1 is set.
"""

import json
import os

from issuescout.agent import AgentConfig, run_agent
from tests.agent.conftest import (
    ScriptedLLM,
    _make_bare_with_files,
    make_final_answer,
    make_response,
)

# A marker string that will never be produced by the trace's structural fields
# (step numbers, outcome names, counts, timings, tool names/ok flags).
_MARKER = "UNIQUE_ISSUE_MARKER_9f3a7c"

# A source file that embeds the marker in a docstring and a string literal.
# The marker appears in search snippets, in the read-file body, and in the
# final-answer evidence text; if any of that leaked into the trace the
# assertions below would catch it.
MARKER_SOURCE = f'''"""Module that exposes the marker constant for tracing tests.

Constant value: {_MARKER}
"""


def get_marker() -> str:
    """Return the module's marker string."""
    return "{_MARKER}"
'''


def _responses() -> list[dict]:
    """search -> read -> final answer, all referencing the marker-bearing file."""
    return [
        make_response(
            tool_calls=[
                {"name": "search_code", "arguments": json.dumps({"query": _MARKER})}
            ]
        ),
        make_response(
            tool_calls=[
                {
                    "name": "read_files_batch",
                    "arguments": json.dumps({"paths": ["marker_mod.py"]}),
                }
            ]
        ),
        make_response(
            text=make_final_answer(
                [
                    {
                        "path": "marker_mod.py",
                        "symbol": "get_marker",
                        "line_start": 7,
                        "line_end": 9,
                        "evidence": [f"found {_MARKER} via search and read"],
                    }
                ]
            )
        ),
    ]


def _run_and_read_trace(tmp_path, env_log_prompts: str | None) -> str:
    """Run the agent over the marker repo, returning the raw trace file text."""
    bare = tmp_path / "trace.git"
    sha = _make_bare_with_files(bare, {"marker_mod.py": MARKER_SOURCE})

    trace_path = tmp_path / "trace.jsonl"
    llm = ScriptedLLM(_responses())

    old = os.environ.get("ISSUESCOUT_LOG_PROMPTS")
    if env_log_prompts is None:
        os.environ.pop("ISSUESCOUT_LOG_PROMPTS", None)
    else:
        os.environ["ISSUESCOUT_LOG_PROMPTS"] = env_log_prompts
    try:
        run_agent(
            "",
            f"crash mentioning {_MARKER}",
            bare,
            sha,
            llm.client,
            AgentConfig(trace_path=trace_path),
        )
    finally:
        if old is None:
            os.environ.pop("ISSUESCOUT_LOG_PROMPTS", None)
        else:
            os.environ["ISSUESCOUT_LOG_PROMPTS"] = old

    assert trace_path.exists(), "agent did not write a trace file"
    return trace_path.read_text(encoding="utf-8")


def _trace_lines(raw: str) -> list[dict]:
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def test_trace_contains_no_tool_result_or_prompt_marker(tmp_path) -> None:
    raw = _run_and_read_trace(tmp_path, None)

    # The marker (present in a search snippet, the read body, and the
    # final-answer evidence text) must appear nowhere in the trace.
    assert _MARKER not in raw
    # Nor the raw issue-body text that formed the prompt.
    assert f"crash mentioning {_MARKER}" not in raw

    # Sanity: the trace is well-formed JSONL and carries the structural fields
    # the spec promises (sizes, counts, tool names, timings) with no content.
    lines = _trace_lines(raw)
    assert lines, "trace file is empty"
    assert lines[0]["tool_calls"][0]["name"] == "search_code"
    assert lines[0]["tool_calls"][0]["ok"] is True
    for entry in lines:
        assert "prompt_text" not in entry
        assert "tool_output" not in entry
        assert "messages" not in entry
        assert entry["outcome"] in (
            "tool_calls",
            "final_answer",
            "budget",
            "max_steps",
            "error",
        )
    # The run reached a final answer, so the trace ends on that step.
    assert lines[-1]["outcome"] == "final_answer"


def test_trace_marker_free_even_with_log_prompts_enabled(tmp_path) -> None:
    # ISSUESCOUT_LOG_PROMPTS=1 only records a redacted flag; it never writes
    # prompt or tool-result bodies into the trace.
    raw = _run_and_read_trace(tmp_path, "1")
    assert _MARKER not in raw

    for entry in _trace_lines(raw):
        assert entry.get("prompt_log_enabled") is True
        assert _MARKER not in json.dumps(entry)
