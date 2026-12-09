"""Whitelisted read-only tool execution for agent orchestration."""

import json
import threading
from pathlib import Path
from typing import Any

from issuescout.baselines.bm25 import BM25Index
from issuescout.llm.types import ToolSpec
from issuescout.tools.repo import (
    PathContainmentError,
    RepoError,
    list_files,
    read_files_batch,
    validate_path_containment,
)

# Tool specifications exposed to the LLM
AGENT_TOOL_SPECS: list[ToolSpec] = [
    ToolSpec(
        name="list_files",
        description="List source file paths in the repository at the target commit.",
        parameters={
            "type": "object",
            "properties": {
                "prefix": {
                    "type": "string",
                    "description": "Optional directory prefix to filter file paths",
                }
            },
            "required": [],
        },
    ),
    ToolSpec(
        name="search_code",
        description=(
            "Full-text search across repository files at the target commit. "
            "Returns repo-relative paths ranked by relevance with a short snippet. "
            "Prefer this over list_files + read_files_batch for locating relevant code."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search terms (issue keywords, identifiers, error text)",
                },
                "top_n": {
                    "type": "integer",
                    "description": "Number of results to return (capped at 20, default 10)",
                    "default": 10,
                },
            },
            "required": ["query"],
        },
    ),
    ToolSpec(
        name="read_files_batch",
        description="Read contents of one or more repo-relative source files at the target commit.",
        parameters={
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of repo-relative file paths (POSIX forward slashes)",
                }
            },
            "required": ["paths"],
        },
    ),
]

_WHITELISTED_TOOLS = frozenset({"list_files", "search_code", "read_files_batch"})

_SEARCH_TOP_N_CAP = 20
_SEARCH_SNIPPET_CHARS = 200

# Lazy BM25 index cache: (repo, commit) -> (index, {path: content}).
# Built once on the first search_code call for a given (bare repo, commit) pair
# and reused for every later call, including across agent loop steps and across
# repeated run_agent calls for the same repo+commit. Content is held only to
# produce snippets; it is never returned verbatim in tool output.
_search_cache: dict[tuple[str, str], tuple[BM25Index, dict[str, str]]] = {}
_search_cache_lock = threading.Lock()


def clear_search_index_cache() -> None:
    """Drop all cached BM25 indexes and their content.

    The cache is keyed by (bare repo path, commit) and is safe to share
    between agent runs (index reads are read-only). Call this from test
    teardown when memory should be reclaimed.
    """
    with _search_cache_lock:
        _search_cache.clear()


def _get_search_index(
    bare_repo_path: Path, commit_sha: str
) -> tuple[BM25Index, dict[str, str]]:
    """Return the cached (index, contents) pair for a repo+commit, building lazily.

    Building lists all source files at the commit and reads their contents
    once. Subsequent calls hit the cache and perform no git I/O.
    """
    key = (str(bare_repo_path), commit_sha)
    with _search_cache_lock:
        cached = _search_cache.get(key)
        if cached is not None:
            return cached

    file_paths = list_files(bare_repo_path, commit_sha)
    contents = read_files_batch(bare_repo_path, commit_sha, file_paths) if file_paths else {}
    documents = [(fp, contents[fp]) for fp in file_paths if fp in contents]
    index = BM25Index()
    index.build(documents)
    entry = (index, contents)
    with _search_cache_lock:
        _search_cache[key] = entry
    return entry


def _run_search(
    bare_repo_path: Path,
    commit_sha: str,
    query: str,
    top_n: int,
) -> dict[str, Any]:
    """Execute a BM25 code search, returning a structured payload.

    The payload echoes only the character count of the query (never the text,
    so trace and log output stay content-free), plus ranked repo-relative
    matches with a short content snippet per hit.
    """
    index, contents = _get_search_index(bare_repo_path, commit_sha)

    results = index.query(query, k=top_n)
    matches = [
        {
            "path": path,
            "score": round(float(score), 4),
            "snippet": _make_snippet(contents.get(path, "")),
        }
        for path, score in results
    ]

    payload: dict[str, Any] = {
        "query_chars": len(query),
        "document_count": len(index),
        "match_count": len(matches),
        "results": matches,
    }
    if not matches and index.is_empty():
        payload["note"] = "No source files were indexed at this commit."
    elif not matches:
        payload["note"] = "No matches found for this query."
    return payload


def _make_snippet(content: str, cap: int = _SEARCH_SNIPPET_CHARS) -> str:
    """Flatten and cap a content snippet for search results."""
    flat = " ".join(content.split())
    if len(flat) <= cap:
        return flat
    return flat[:cap] + "..."


def _truncate_output(text: str, max_chars: int) -> str:
    """Truncate tool output string if it exceeds max_chars."""
    if len(text) <= max_chars:
        return text
    marker = "\n... [truncated]"
    cut_len = max(0, max_chars - len(marker))
    return text[:cut_len] + marker


def execute_tool(
    name: str,
    args: dict[str, Any],
    bare_repo_path: Path,
    commit_sha: str,
    max_result_chars: int = 4000,
) -> str:
    """Execute a whitelisted tool call safely.

    Args:
        name: Name of tool to execute
        args: Parsed tool arguments dictionary
        bare_repo_path: Path to bare git repository
        commit_sha: Commit SHA to operate against
        max_result_chars: Character limit for output truncation

    Returns:
        JSON string response for tool output message
    """
    if name not in _WHITELISTED_TOOLS:
        res = {
            "error": (
                f"Unknown tool '{name}'. Available tools: "
                "list_files, search_code, read_files_batch."
            )
        }
        return json.dumps(res)

    try:
        if name == "list_files":
            prefix = args.get("prefix")
            if prefix and isinstance(prefix, str):
                # Validate prefix path containment format
                if prefix.startswith("/") or "\\" in prefix or ".." in prefix.split("/"):
                    res = {"error": f"Invalid prefix path format: {prefix}"}
                    return json.dumps(res)

            files = list_files(bare_repo_path, commit_sha)
            if prefix and isinstance(prefix, str):
                files = [f for f in files if f.startswith(prefix)]

            out = json.dumps({"files": files, "count": len(files)})
            return _truncate_output(out, max_result_chars)

        elif name == "search_code":
            query = args.get("query")
            if not isinstance(query, str) or not query.strip():
                res = {"error": "search_code requires a non-empty 'query' string."}
                return json.dumps(res)

            top_n_raw = args.get("top_n", 10)
            try:
                top_n = int(top_n_raw)
            except (TypeError, ValueError):
                top_n = 10
            top_n = max(1, min(top_n, _SEARCH_TOP_N_CAP))

            payload = _run_search(bare_repo_path, commit_sha, query, top_n)
            out = json.dumps(payload)
            return _truncate_output(out, max_result_chars)

        elif name == "read_files_batch":
            paths = args.get("paths")
            if not isinstance(paths, list) or not paths:
                res = {"error": "read_files_batch requires a non-empty 'paths' list."}
                return json.dumps(res)

            # Validate each path containment first
            valid_paths: list[str] = []
            errors: dict[str, str] = {}

            for p in paths:
                if not isinstance(p, str) or not p:
                    errors[str(p)] = "Path must be a non-empty string"
                    continue
                try:
                    validate_path_containment(bare_repo_path, p)
                    valid_paths.append(p)
                except PathContainmentError as e:
                    errors[p] = f"Path rejection: {e}"

            if valid_paths:
                contents = read_files_batch(bare_repo_path, commit_sha, valid_paths)
            else:
                contents = {}

            payload = {
                "files": contents,
                "read_count": len(contents),
                "errors": errors if errors else None,
            }
            out = json.dumps(payload)
            return _truncate_output(out, max_result_chars)

        res = {"error": f"Unsupported tool '{name}'."}
        return json.dumps(res)

    except RepoError as e:
        res = {"error": f"Repository error executing tool '{name}': {e}"}
        return json.dumps(res)
    except Exception as e:
        res = {"error": f"Unexpected error executing tool '{name}': {e}"}
        return json.dumps(res)
