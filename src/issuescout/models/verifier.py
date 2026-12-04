"""Verifier models for citation and localization verification."""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from issuescout.models.citation import Citation


class VerdictReason(StrEnum):
    """Reason enum for citation verification verdicts."""

    OK = "OK"
    PATH_INVALID = "PATH_INVALID"
    PATH_NOT_FOUND = "PATH_NOT_FOUND"
    NOT_A_FILE = "NOT_A_FILE"
    BINARY_OR_TOO_LARGE = "BINARY_OR_TOO_LARGE"
    LINE_RANGE_INVALID = "LINE_RANGE_INVALID"
    SYMBOL_NOT_FOUND = "SYMBOL_NOT_FOUND"
    SYMBOL_RANGE_MISMATCH = "SYMBOL_RANGE_MISMATCH"
    UNSUPPORTED_LANGUAGE = "UNSUPPORTED_LANGUAGE"


class CitationVerdict(BaseModel):
    """Verdict for a single citation verification check."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    citation: Citation = Field(description="The citation that was verified")
    reason: VerdictReason = Field(description="Verification verdict reason")
    detail: str = Field(description="Human-readable explanation of the verdict")

    @property
    def is_valid(self) -> bool:
        """Return True if citation is valid (reason == OK)."""
        return self.reason == VerdictReason.OK


class VerificationReport(BaseModel):
    """Aggregate report for verifying a LocalizationResult."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    verdicts: list[CitationVerdict] = Field(description="Per-citation verification verdicts")
    valid_count: int = Field(ge=0, description="Count of valid citations")
    total_count: int = Field(ge=0, description="Total count of citations verified")
    citation_validity_rate: float = Field(
        ge=0.0, le=1.0, description="Ratio of valid citations to total citations (1.0 if total==0)"
    )
    valid_candidates: list[int] = Field(
        description="0-indexed list of candidate indices that passed verification"
    )
