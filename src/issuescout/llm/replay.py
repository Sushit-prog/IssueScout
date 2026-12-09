"""Replay cassette manager for deterministic LLM testing."""

import hashlib
import json
import re
from enum import StrEnum
from pathlib import Path
from typing import Any

from issuescout.llm.types import LLMRequest, LLMResponse

_VOLATILE_PATH_PATTERN = re.compile(
    r'(?:[A-Za-z]:)?/(?:[^\s"\'\:\n\r]+/)*(?:tmp|temp|checkout|wt|pytest-of-[^\s"\'\:\n\r/]+)[^\s"\'\:\n\r]*',
    re.IGNORECASE,
)


def _normalize_str(s: str) -> str:
    """Normalize path separators and volatile temp/checkout directories in strings."""
    s = s.replace("\\", "/")
    return _VOLATILE_PATH_PATTERN.sub("<TMP_PATH>", s)


def _normalize_val(val: Any) -> Any:
    """Recursively normalize strings in dicts/lists for stable request hashing."""
    if isinstance(val, str):
        return _normalize_str(val)
    if isinstance(val, dict):
        return {k: _normalize_val(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_normalize_val(item) for item in val]
    return val


class CassetteMode(StrEnum):
    """Execution mode for cassette replay system."""

    LIVE = "live"
    RECORD = "record"
    REPLAY = "replay"


class CassetteMiss(Exception):
    """Raised when a request is not found in replay cassette."""


def compute_request_hash(request: LLMRequest) -> str:
    """Compute a deterministic hash of a normalized LLM request.

    Normalizes volatile checkout/temp paths and backslashes so identical logical
    conversations run across different temporary checkouts yield identical hashes.
    """
    raw_msgs = [m.to_dict() for m in request.messages]
    tools_spec = [t.to_dict() for t in request.tools] if request.tools else None

    norm = {
        "model": request.model or "",
        "messages": raw_msgs,
        "tools": tools_spec,
        "temperature": request.temperature,
        "max_tokens": request.max_tokens,
    }

    norm_clean = _normalize_val(norm)
    raw_str = json.dumps(norm_clean, sort_keys=True)
    return hashlib.sha256(raw_str.encode("utf-8")).hexdigest()


class ReplayManager:
    """Cassette recording and replay manager."""

    def __init__(self, mode: CassetteMode | str, path: Path | str | None = None) -> None:
        self.mode = CassetteMode(mode) if isinstance(mode, str) else mode
        self.path = Path(path) if path else None
        self._cassette: dict[str, dict[str, Any]] = {}

        if self.mode == CassetteMode.REPLAY:
            if self.path is None or not self.path.exists():
                raise CassetteMiss(f"Cassette file not found: {self.path}")
            self._load()
        elif self.path and self.path.exists():
            self._load()

    def _load(self) -> None:
        if self.path and self.path.exists():
            with self.path.open("r", encoding="utf-8") as f:
                self._cassette = json.load(f)

    def get(self, request: LLMRequest) -> LLMResponse | None:
        """Fetch recorded response or raise CassetteMiss in replay mode.

        In REPLAY mode, misses NEVER fall through to live execution.
        """
        if self.mode == CassetteMode.REPLAY:
            req_hash = compute_request_hash(request)
            if req_hash not in self._cassette:
                raise CassetteMiss(
                    f"No recorded cassette response for request hash {req_hash[:12]} "
                    f"in mode {self.mode}"
                )
            cached_dict = self._cassette[req_hash]
            return LLMResponse(**cached_dict)
        return None

    def save(self, request: LLMRequest, response: LLMResponse) -> None:
        """Record response to cassette file if in RECORD mode."""
        if self.mode == CassetteMode.RECORD and self.path:
            req_hash = compute_request_hash(request)
            self._cassette[req_hash] = response.model_dump()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("w", encoding="utf-8") as f:
                json.dump(self._cassette, f, indent=2)
