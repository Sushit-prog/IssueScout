"""Whitelisted read-only tool execution for agent orchestration."""

import json
from pathlib import Path
from typing import Any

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

_WHITELISTED_TOOLS = frozenset({"list_files", "read_files_batch"})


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
        res = {"error": f"Unknown tool '{name}'. Available tools: list_files, read_files_batch."}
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
