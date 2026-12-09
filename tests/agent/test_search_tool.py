"""Tests for the search_code agent tool.

Uses a scripted fake LLM completion (no network) against a real local bare
repo. The BM25 index is built lazily once per (repo, commit) and reused.
"""

import json

import pytest

from issuescout.agent import run_agent
from issuescout.agent.tools import clear_search_index_cache, execute_tool
from tests.agent.conftest import (
    LOAD_RANGE,
    ScriptedLLM,
    _make_bare_with_files,
    make_final_answer,
    make_response,
)

MULTI_SOURCE = {
    "src/auth.py": """def authenticate(user, token):
    if not token:
        raise PermissionError("no token")
    return user
""",
    "src/billing.py": """def charge(card, amount):
    total = amount * 2
    return total
""",
    "src/stable.py": """import json


def load(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def save(data: dict, path: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)

""",
}


@pytest.fixture(autouse=True)
def _fresh_search_cache():
    clear_search_index_cache()
    yield
    clear_search_index_cache()


@pytest.fixture
def multi_bare(tmp_path):
    bare = tmp_path / "search.git"
    return bare, _make_bare_with_files(bare, MULTI_SOURCE)


def test_search_returns_expected_files(multi_bare):
    bare, sha = multi_bare
    out = json.loads(
        execute_tool("search_code", {"query": "charge billing", "top_n": 5}, bare, sha)
    )
    paths = [r["path"] for r in out["results"]]
    assert "src/billing.py" in paths
    assert out["results"][0]["path"] == "src/billing.py"
    for r in out["results"]:
        assert r["score"] > 0
        assert isinstance(r["snippet"], str)


def test_search_top_n_clamped_at_20(multi_bare):
    bare, sha = multi_bare
    out = json.loads(
        execute_tool("search_code", {"query": "user", "top_n": 999}, bare, sha)
    )
    assert out["match_count"] <= 20
    assert out["match_count"] <= len(out["results"])


def test_search_empty_query_is_structured_error(multi_bare):
    bare, sha = multi_bare
    out = json.loads(execute_tool("search_code", {"query": "   "}, bare, sha))
    assert "error" in out
    out2 = json.loads(execute_tool("search_code", {}, bare, sha))
    assert "error" in out2


def test_search_traversal_query_harmless(multi_bare):
    bare, sha = multi_bare
    out = json.loads(
        execute_tool(
            "search_code",
            {"query": "../../../etc/passwd /absolute/path ../sneaky", "top_n": 5},
            bare,
            sha,
        )
    )
    assert "error" not in out
    for r in out["results"]:
        assert not r["path"].startswith("/")
        assert ".." not in r["path"].split("/")
        assert "\\" not in r["path"]


def test_search_output_has_no_absolute_paths(multi_bare):
    bare, sha = multi_bare
    raw = execute_tool("search_code", {"query": "json load", "top_n": 5}, bare, sha)
    for r in json.loads(raw)["results"]:
        assert not r["path"].startswith("/")
        assert str(bare.resolve()) not in r["path"]
    assert str(bare.resolve()) not in raw


def test_search_index_built_once_and_reused(multi_bare):
    bare, sha = multi_bare
    n1 = json.loads(
        execute_tool("search_code", {"query": "token auth"}, bare, sha)
    )["document_count"]
    n2 = json.loads(
        execute_tool("search_code", {"query": "charge"}, bare, sha)
    )["document_count"]
    assert n1 == n2 == 3
    # A second full agent run reuses the same cache entry.
    responses = [
        make_response(
            tool_calls=[{"name": "search_code", "arguments": json.dumps({"query": "load"})}]
        ),
        make_response(text=make_final_answer([])),
    ]
    llm = ScriptedLLM(responses)
    result = run_agent("", "body", bare, sha, llm.client)
    assert result.stop_reason == "final_answer"


def test_search_via_agent_loop(multi_bare):
    bare, sha = multi_bare
    responses = [
        make_response(
            tool_calls=[{"name": "search_code", "arguments": json.dumps({"query": "save"})}]
        ),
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
                        "evidence": ["found via search, opened and inspected"],
                    }
                ]
            )
        ),
    ]
    llm = ScriptedLLM(responses)
    result = run_agent("", "body", bare, sha, llm.client)

    assert result.stop_reason == "final_answer"
    search_call = result.steps[0].tool_calls[0]
    assert search_call["name"] == "search_code"
    assert search_call["ok"] is True


def test_unknown_tool_message_lists_search_code(multi_bare):
    bare, sha = multi_bare
    out = json.loads(execute_tool("rm_rf", {}, bare, sha))
    assert "search_code" in out["error"]
