"""Data models for agent configuration, execution steps, and results."""

from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class AgentConfig(BaseModel):
    """Configuration for agent execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_steps: int = Field(default=12, ge=1, description="Maximum LLM loop turns")
    max_tool_calls_per_step: int = Field(
        default=4, ge=1, description="Maximum tool calls executed per step"
    )
    trace_path: Path | None = Field(
        default=None, description="Optional path to write JSONL step trace"
    )
    max_result_chars: int = Field(
        default=4000, ge=100, description="Maximum characters per tool output"
    )


class AgentStep(BaseModel):
    """Record of a single step in the agent execution loop."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    index: int = Field(ge=0, description="0-indexed step number")
    outcome: str = Field(
        description="Step outcome: tool_calls, final_answer, budget, max_steps, or error"
    )
    tool_calls: list[dict[str, Any]] = Field(
        default_factory=list, description="Executed tool call summaries"
    )
    skipped_tool_calls: int = Field(
        default=0, ge=0, description="Count of tool calls skipped due to per-step limit"
    )
    tool_errors: int = Field(
        default=0, ge=0, description="Count of tool errors (invalid args, unknown tool, etc)"
    )
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    latency_s: float = Field(default=0.0, ge=0.0)


class AgentCandidate(BaseModel):
    """A candidate emitted by the model before citation verification."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    symbol: str | None = None
    line_start: int = Field(default=1, ge=1)
    line_end: int = Field(default=1, ge=1)
    evidence: list[str] = Field(default_factory=list)


class AgentResult(BaseModel):
    """Final result of agent localization execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidates: list[AgentCandidate] = Field(
        default_factory=list, description="Post-verification valid candidates"
    )
    pre_verification_candidates: list[AgentCandidate] = Field(
        default_factory=list, description="Pre-verification raw candidates from LLM"
    )
    stop_reason: str = Field(
        description="Reason for termination: final_answer, budget, max_steps, or error"
    )
    steps: list[AgentStep] = Field(default_factory=list, description="Execution step trace")
    usage: dict[str, float | int] = Field(
        default_factory=dict, description="Total resource usage summary"
    )
    dropped_citations: int = Field(
        default=0, ge=0, description="Count of citations dropped by strict verification"
    )
