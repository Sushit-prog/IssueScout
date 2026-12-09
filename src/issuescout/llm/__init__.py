"""LLM wrapper package.

This is the ONLY place litellm is imported. It provides a budget-enforced,
logged, replayable client for the agent loop.
"""

from issuescout.llm.budget import Budget, BudgetExceeded, BudgetSnapshot
from issuescout.llm.client import ConfigError, CostAbortError, LLMClient
from issuescout.llm.log import compute_request_id, log_call
from issuescout.llm.replay import CassetteMiss, CassetteMode, ReplayManager, compute_request_hash
from issuescout.llm.types import LLMRequest, LLMResponse, Message, ToolCall, ToolSpec

__all__ = [
    "Budget",
    "BudgetExceeded",
    "BudgetSnapshot",
    "CassetteMiss",
    "CassetteMode",
    "ConfigError",
    "CostAbortError",
    "LLMClient",
    "LLMRequest",
    "LLMResponse",
    "Message",
    "ReplayManager",
    "ToolCall",
    "ToolSpec",
    "compute_request_hash",
    "compute_request_id",
    "log_call",
]
