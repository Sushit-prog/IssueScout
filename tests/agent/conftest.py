"""Shared fixtures for agent tests.

All tests use a scripted fake LLM completion function (no network) against a
real bare git repository built locally. Bare-repo helpers are self-contained
here to keep the agent test package import-independent.
"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

# A stable source with 1-indexed line ranges referenced below:
# load -> 3-5, save -> 7-9
STABLE_SOURCE = """import json


def load(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def save(data: dict, path: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)


"""


# 1-indexed line ranges for the symbols above: load -> 4-6, save -> 9-11.
LOAD_RANGE = (4, 6)


def _make_bare_with_files(path: Path, files: dict[str, str]) -> str:
    """Create a bare repo, add `files` in a worktree, commit; return the SHA."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@test.com"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        worktree = Path(tmpdir) / "worktree"
        subprocess.run(
            ["git", "worktree", "add", str(worktree)],
            cwd=path,
            check=True,
            capture_output=True,
        )
        for rel, content in files.items():
            dest = worktree / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
            subprocess.run(["git", "add", rel], cwd=worktree, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "Add files"],
            cwd=worktree,
            check=True,
            capture_output=True,
        )
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=worktree,
            check=True,
            capture_output=True,
            text=True,
        )
        commit_sha = result.stdout.strip()
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(worktree)],
            cwd=path,
            check=True,
            capture_output=True,
        )
    return commit_sha


@pytest.fixture
def search_bare(tmp_path: Path) -> tuple[Path, str]:
    """Bare repo containing src/stable.py; returns (bare_path, commit_sha)."""
    bare = tmp_path / "agent.git"
    return bare, _make_bare_with_files(bare, {"src/stable.py": STABLE_SOURCE})


def make_response(
    text: str | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
    cost_usd: float = 0.0,
) -> dict[str, Any]:
    """Build a provider-shaped completion response dict the client normalizes.

    ``tool_calls`` items are ``{"name": ..., "arguments": <json str>, "id": ...}``.
    """
    message: dict[str, Any] = {"content": text}
    if tool_calls is not None:
        message["tool_calls"] = [
            {
                "id": tc.get("id", f"call_{i}"),
                "type": "function",
                "function": {
                    "name": tc["name"],
                    "arguments": tc.get("arguments", "{}"),
                },
            }
            for i, tc in enumerate(tool_calls)
        ]
    return {
        "choices": [{"message": message}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
        "cost_usd": cost_usd,
    }


def make_final_answer(candidates: list[dict[str, Any]]) -> str:
    """Serialize the agent final-answer JSON payload."""
    return json.dumps({"candidates": candidates})


class ScriptedLLM:
    """A scripted stand-in built around a real LLMClient with a fake fn.

    ``responses`` is consumed in order; each entry is the provider-shaped dict
    returned by ``make_response``. When responses run out, the fake raises so a
    hang is surfaced as a failure rather than an infinite loop.
    """

    def __init__(
        self,
        responses: list[dict[str, Any]],
        *,
        budget: Any | None = None,
        replay: Any | None = None,
        model: str = "fake-model",
    ) -> None:
        from issuescout.llm import LLMClient

        calls: list[dict[str, Any]] = []
        state = {"i": 0}

        def completion_fn(**kwargs: Any) -> dict[str, Any]:
            calls.append(kwargs)
            if state["i"] >= len(responses):
                raise RuntimeError("Scripted LLM responses exhausted")
            resp = responses[state["i"]]
            state["i"] += 1
            return resp

        self._client = LLMClient(
            model=model,
            budget=budget,
            completion_fn=completion_fn,
            replay=replay,
        )
        self.client = self._client
        self.calls = calls
