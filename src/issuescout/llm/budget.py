"""Thread-safe budget enforcement for LLM execution."""

import threading
from dataclasses import dataclass

from issuescout.llm.types import LLMResponse


class BudgetExceeded(Exception):
    """Raised when LLM usage exceeds configured budget limits."""


@dataclass(frozen=True)
class BudgetSnapshot:
    """Snapshot of current budget usage and limits."""

    tokens_used: int
    cost_usd: float
    calls: int
    tokens_remaining: int
    cost_remaining_usd: float
    calls_remaining: int


class Budget:
    """Thread-safe budget manager tracking tokens, cost, and call counts.

    Free-tier models may report cost 0 or None (unpriced). When cost is 0.0 or
    None, the cost cap is inactive; token and call caps are the primary caps and
    continue to be strictly enforced.
    """

    def __init__(
        self,
        max_tokens: int = 100_000,
        max_cost_usd: float = 0.5,
        max_calls: int = 50,
    ) -> None:
        if max_tokens <= 0:
            raise ValueError("max_tokens must be positive")
        if max_cost_usd < 0:
            raise ValueError("max_cost_usd must be non-negative")
        if max_calls <= 0:
            raise ValueError("max_calls must be positive")

        self.max_tokens = max_tokens
        self.max_cost_usd = max_cost_usd
        self.max_calls = max_calls

        self._tokens_used = 0
        self._cost_used = 0.0
        self._calls = 0
        self._lock = threading.Lock()

    def check_before(self, estimated_prompt_tokens: int = 0) -> None:
        """Raise BudgetExceeded BEFORE a call that would exceed any limit."""
        with self._lock:
            if self._calls >= self.max_calls:
                raise BudgetExceeded(
                    f"Max call budget reached: {self._calls}/{self.max_calls} calls"
                )
            if self._tokens_used + estimated_prompt_tokens > self.max_tokens:
                raise BudgetExceeded(
                    f"Token budget would be exceeded: {self._tokens_used} used + "
                    f"{estimated_prompt_tokens} estimated > {self.max_tokens} max"
                )
            if self.max_cost_usd > 0.0 and self._cost_used >= self.max_cost_usd:
                raise BudgetExceeded(
                    f"Cost budget exceeded: ${self._cost_used:.4f} spent >= "
                    f"${self.max_cost_usd:.4f} max"
                )

    def record(
        self, response_or_tokens: LLMResponse | int, cost: float = 0.0
    ) -> None:
        """Update spent totals after a call attempt or completion.

        Accepts either a full :class:`LLMResponse` (used by the client) or a raw
        token count with optional cost (used by tests and manual bookkeeping).
        """
        with self._lock:
            if isinstance(response_or_tokens, LLMResponse):
                tokens = (
                    response_or_tokens.prompt_tokens
                    + response_or_tokens.completion_tokens
                )
                cost_val = response_or_tokens.cost_usd or 0.0
            else:
                tokens = response_or_tokens
                cost_val = cost or 0.0

            self._tokens_used += tokens
            self._cost_used += cost_val
            self._calls += 1

            if self._tokens_used > self.max_tokens:
                raise BudgetExceeded(
                    f"Token budget exceeded: {self._tokens_used} / {self.max_tokens}"
                )
            if self.max_cost_usd > 0.0 and self._cost_used > self.max_cost_usd:
                raise BudgetExceeded(
                    f"Cost budget exceeded: ${self._cost_used:.4f} / "
                    f"${self.max_cost_usd:.4f}"
                )

    def record_replayed(self, response: LLMResponse) -> None:
        """Record usage from a replayed cassette response without raising BudgetExceeded.

        Updates spent token, cost, and call totals, but bypasses limit checks so
        replayed execution does not fail mid-test if budget limits were tight.
        """
        with self._lock:
            tokens = response.prompt_tokens + response.completion_tokens
            cost_val = response.cost_usd or 0.0
            self._tokens_used += tokens
            self._cost_used += cost_val
            self._calls += 1

    def remaining(self) -> dict[str, float | int]:
        """Return remaining budget amounts."""
        with self._lock:
            return {
                "tokens": max(0, self.max_tokens - self._tokens_used),
                "cost_usd": max(0.0, self.max_cost_usd - self._cost_used),
                "calls": max(0, self.max_calls - self._calls),
            }

    def snapshot(self) -> BudgetSnapshot:
        """Return a point-in-time snapshot of budget state."""
        with self._lock:
            return BudgetSnapshot(
                tokens_used=self._tokens_used,
                cost_usd=self._cost_used,
                calls=self._calls,
                tokens_remaining=max(0, self.max_tokens - self._tokens_used),
                cost_remaining_usd=max(0.0, self.max_cost_usd - self._cost_used),
                calls_remaining=max(0, self.max_calls - self._calls),
            )
