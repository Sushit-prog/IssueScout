"""JSONL logging for LLM call traces with privacy/security redaction."""

import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path

from issuescout.llm.types import LLMRequest, LLMResponse

logger = logging.getLogger("issuescout.llm")

# Pattern for redacting sensitive tokens/keys
KEY_PATTERN = re.compile(
    r"(sk-[a-zA-Z0-9_\-]{20,}|Bearer\s+[a-zA-Z0-9_\-\.]+|ghp_[a-zA-Z0-9]{36}|github_pat_[a-zA-Z0-9_]{22,})"
)


def _redact(text: str) -> str:
    """Redact API keys and secret tokens from text."""
    return KEY_PATTERN.sub("[REDACTED_KEY]", text)


def compute_request_id(request: LLMRequest) -> str:
    """Compute a stable hash identifier for a request."""
    # Convert messages to stable dict representation
    raw_msgs = [m.to_dict() for m in request.messages]
    raw_str = json.dumps(
        {
            "model": request.model,
            "messages": raw_msgs,
            "tools": [t.to_dict() for t in request.tools] if request.tools else None,
            "temperature": request.temperature,
        },
        sort_keys=True,
    )
    return hashlib.sha256(raw_str.encode("utf-8")).hexdigest()[:16]


def log_call(
    request: LLMRequest,
    response: LLMResponse,
    latency_s: float,
    retry_count: int = 0,
    outcome: str = "success",
    log_path: Path | None = None,
) -> dict[str, str | float | int | dict[str, int]]:
    """Log LLM call details to JSONL format and Python logger.

    Never logs API keys or prompt text unless ISSUESCOUT_LOG_PROMPTS=1.
    """
    request_id = compute_request_id(request)

    log_entry: dict[str, str | float | int | dict[str, int]] = {
        "timestamp": time.time(),
        "request_id": request_id,
        "model": response.model,
        "prompt_tokens": response.prompt_tokens,
        "completion_tokens": response.completion_tokens,
        "total_tokens": response.prompt_tokens + response.completion_tokens,
        "cost_usd": response.cost_usd,
        "latency_s": round(latency_s, 4),
        "retry_count": retry_count,
        "outcome": outcome,
    }

    # Include prompt content only if explicitly configured
    if os.environ.get("ISSUESCOUT_LOG_PROMPTS") == "1":
        prompt_text = "\n".join([m.content or "" for m in request.messages])
        log_entry["prompt"] = _redact(prompt_text)

    log_str = json.dumps(log_entry)
    logger.info(_redact(log_str))

    if log_path is not None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as f:
                f.write(log_str + "\n")
        except Exception as e:
            logger.warning(f"Failed to write log to {log_path}: {e}")

    return log_entry
