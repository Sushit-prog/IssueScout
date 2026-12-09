"""Budget-enforced, logged, replayable LLM client."""

import json
import logging
import os
import random
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import litellm

from issuescout.llm.budget import Budget
from issuescout.llm.log import log_call
from issuescout.llm.replay import ReplayManager
from issuescout.llm.types import LLMRequest, LLMResponse, ToolCall

logger = logging.getLogger("issuescout.llm")


class ConfigError(Exception):
    """Raised when LLM client configuration is missing or invalid."""


class CostAbortError(Exception):
    """Raised when a response reports a non-zero cost and zero-cost is enforced.

    Live free-tier runs set ``enforce_zero_cost`` on the client so that the
    first paid response aborts the run instead of continuing to spend.
    """


def _is_retriable_error(exc: Exception) -> bool:
    """Determine if an exception is a rate-limit or transient server error."""
    status_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status_code in (401, 403, 400):
        return False
    if status_code in (429, 500, 502, 503, 504):
        return True

    exc_name = type(exc).__name__
    if any(
        non_retry in exc_name
        for non_retry in ("Auth", "Permission", "BadRequest", "InvalidRequest", "NotFound")
    ):
        return False
    if any(
        transient in exc_name
        for transient in (
            "RateLimit",
            "Connection",
            "Timeout",
            "ServiceUnavailable",
            "InternalServer",
        )
    ):
        return True

    return False


def _is_rate_limit_error(exc: Exception) -> bool:
    """True when the exception is a 429 / rate-limit error (a retriable subset)."""
    status_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status_code == 429:
        return True
    return "RateLimit" in type(exc).__name__


def _parse_tool_call_args(args_raw: Any) -> dict[str, Any]:
    """Parse tool call arguments string or dict gracefully."""
    if isinstance(args_raw, dict):
        return args_raw
    if isinstance(args_raw, str):
        try:
            val = json.loads(args_raw)
            if isinstance(val, dict):
                return val
            return {"value": val}
        except (json.JSONDecodeError, ValueError):
            return {"raw_arguments": args_raw}
    return {}


class LLMClient:
    """LLM client wrapping LiteLLM with budget enforcement, logging, and cassette replay."""

    def __init__(
        self,
        model: str | None = None,
        budget: Budget | None = None,
        log_path: Path | None = None,
        completion_fn: Callable[..., Any] | None = None,
        replay: ReplayManager | None = None,
        rate_limit_min_interval_s: float | None = None,
        enforce_zero_cost: bool | None = None,
    ) -> None:
        target_model = model or os.environ.get("ISSUESCOUT_MODEL") or os.environ.get("LLM_MODEL")
        if not target_model:
            raise ConfigError(
                "No LLM model configured. Specify model parameter or set "
                "ISSUESCOUT_MODEL / LLM_MODEL env var."
            )
        self.model = target_model

        if budget is not None:
            self.budget = budget
        else:
            env_tokens = int(os.environ.get("RUN_TOKEN_BUDGET", "100000"))
            env_cost = float(os.environ.get("RUN_COST_BUDGET_USD", "0.50"))
            self.budget = Budget(max_tokens=env_tokens, max_cost_usd=env_cost)

        self.log_path = log_path
        self.completion_fn = completion_fn or litellm.completion
        self.replay = replay
        # Client-side rate limiting for free-tier providers: enforce a minimum
        # wall-clock interval between live calls. None (default) disables it.
        # Overridable via ISSUESCOUT_RATE_LIMIT_S (empty/unset = disabled).
        if rate_limit_min_interval_s is None:
            env_rl = os.environ.get("ISSUESCOUT_RATE_LIMIT_S", "").strip()
            rate_limit_min_interval_s = float(env_rl) if env_rl else None
        self.rate_limit_min_interval_s = rate_limit_min_interval_s
        # Free-tier guard: abort the run on the first paid response. Overridable
        # via ISSUESCOUT_ENFORCE_ZERO_COST=1 (default off).
        if enforce_zero_cost is None:
            enforce_zero_cost = os.environ.get("ISSUESCOUT_ENFORCE_ZERO_COST", "0") == "1"
        self.enforce_zero_cost = enforce_zero_cost
        self._last_call_wall_time: float | None = None

    def _wait_for_rate_limit(self) -> None:
        """Sleep to keep live calls spaced at least ``rate_limit_min_interval_s`` apart.

        No-op when rate limiting is disabled (the default) or when the interval
        is already satisfied. Only live calls update ``_last_call_wall_time``;
        replayed responses never reset the timer, so a replay burst cannot mask
        that the next live call still needs spacing.
        """
        if self.rate_limit_min_interval_s is None or self.rate_limit_min_interval_s <= 0:
            return
        last = self._last_call_wall_time
        if last is None:
            return
        wait = self.rate_limit_min_interval_s - (time.perf_counter() - last)
        if wait > 0:
            time.sleep(wait)

    def complete(self, request: LLMRequest) -> LLMResponse:
        """Send completion request to LLM, enforcing budget and handling retries."""
        target_model = request.model or self.model

        # Rough token estimation for prompt check before call
        estimated_prompt_tokens = sum(len(m.content or "") for m in request.messages) // 4

        # Check replay cassette first
        if self.replay is not None:
            cached_resp = self.replay.get(request)
            if cached_resp is not None:
                self.budget.record_replayed(cached_resp)
                log_call(
                    request=request,
                    response=cached_resp,
                    latency_s=cached_resp.latency_s,
                    retry_count=0,
                    outcome="replay",
                    log_path=self.log_path,
                )
                return cached_resp

        self._wait_for_rate_limit()

        max_retries = 3
        attempt = 0
        backoff_base = 0.1

        while True:
            # Each call attempt (initial + retry) checks budget
            self.budget.check_before(estimated_prompt_tokens)

            start_time = time.perf_counter()

            # Format messages and tools for completion API
            messages_payload = [m.to_dict() for m in request.messages]
            tools_payload = (
                [t.to_dict() for t in request.tools] if request.tools is not None else None
            )

            kwargs: dict[str, Any] = {
                "model": target_model,
                "messages": messages_payload,
                "temperature": request.temperature,
            }
            if tools_payload is not None:
                kwargs["tools"] = tools_payload
            if request.max_tokens is not None:
                kwargs["max_tokens"] = request.max_tokens

            try:
                res = self.completion_fn(**kwargs)
                latency_s = time.perf_counter() - start_time

                response = self._normalize_response(res, target_model, latency_s)

                # Free-tier guard: abort the run on the first paid response
                # instead of continuing to spend.
                if self.enforce_zero_cost and (response.cost_usd or 0.0) > 0.0:
                    raise CostAbortError(
                        f"Response reported cost ${response.cost_usd:.6f}; "
                        "zero-cost enforcement is enabled — aborting run."
                    )

                self._last_call_wall_time = time.perf_counter()

                # Record usage in budget
                self.budget.record(response)

                # Record to cassette if active
                if self.replay is not None:
                    self.replay.save(request, response)

                # Log call trace
                log_call(
                    request=request,
                    response=response,
                    latency_s=latency_s,
                    retry_count=attempt,
                    outcome="success",
                    log_path=self.log_path,
                )

                return response

            except Exception as exc:
                latency_s = time.perf_counter() - start_time

                # Every attempt that reached the provider counts against max_calls,
                # including failed (retryable) ones.
                self.budget.record(0)
                self._last_call_wall_time = time.perf_counter()

                if _is_retriable_error(exc) and attempt < max_retries:
                    attempt += 1
                    # Rate-limit (429) gets a long backoff to stay inside
                    # free-tier limits; other transient errors use the short
                    # exponential schedule.
                    if _is_rate_limit_error(exc):
                        sleep_time = 5.0 * (2**attempt) + random.uniform(0.1, 0.5)
                    else:
                        sleep_time = backoff_base * (2**attempt) + random.uniform(0.01, 0.05)
                    logger.info(
                        "Retrying after %s in %.2fs (attempt %d)",
                        type(exc).__name__,
                        sleep_time,
                        attempt,
                    )
                    time.sleep(sleep_time)
                    continue

                # Non-retriable error or out of retries
                log_call(
                    request=request,
                    response=LLMResponse(
                        text=None,
                        tool_calls=[],
                        prompt_tokens=0,
                        completion_tokens=0,
                        cost_usd=0.0,
                        model=target_model,
                        latency_s=latency_s,
                    ),
                    latency_s=latency_s,
                    retry_count=attempt,
                    outcome=f"error: {type(exc).__name__}",
                    log_path=self.log_path,
                )
                raise exc

    def _normalize_response(self, res: Any, model: str, latency_s: float) -> LLMResponse:
        """Normalize different completion response structures to LLMResponse."""
        if isinstance(res, dict):
            choices = res.get("choices", [{}])
            msg = choices[0].get("message", {}) if choices else {}
            text = msg.get("content")
            raw_tool_calls = msg.get("tool_calls", [])

            usage = res.get("usage", {})
            prompt_tokens = usage.get("prompt_tokens", 0)
            completion_tokens = usage.get("completion_tokens", 0)
            cost_usd = res.get("cost_usd", 0.0)
        else:
            # Object response (LiteLLM ModelResponse or mock object)
            choices = getattr(res, "choices", [])
            msg = choices[0].message if choices else None
            text = getattr(msg, "content", None) if msg else None
            raw_tool_calls = getattr(msg, "tool_calls", []) if msg else []

            usage = getattr(res, "usage", None)
            prompt_tokens = getattr(usage, "prompt_tokens", 0) if usage else 0
            completion_tokens = getattr(usage, "completion_tokens", 0) if usage else 0
            cost_usd = getattr(res, "_cost", 0.0)
            if cost_usd == 0.0:
                try:
                    cost_usd = float(litellm.completion_cost(completion_response=res))
                except Exception:
                    cost_usd = 0.0

        tool_calls: list[ToolCall] = []
        if raw_tool_calls:
            for tc in raw_tool_calls:
                if isinstance(tc, dict):
                    tc_id = tc.get("id", "")
                    fn = tc.get("function", {})
                    fn_name = fn.get("name", "")
                    fn_args = fn.get("arguments", {})
                else:
                    tc_id = getattr(tc, "id", "")
                    fn = getattr(tc, "function", None)
                    fn_name = getattr(fn, "name", "") if fn else ""
                    fn_args = getattr(fn, "arguments", {}) if fn else {}

                parsed_args = _parse_tool_call_args(fn_args)
                tool_calls.append(ToolCall(id=tc_id, name=fn_name, args=parsed_args))

        return LLMResponse(
            text=text,
            tool_calls=tool_calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost_usd,
            model=model,
            latency_s=latency_s,
        )
