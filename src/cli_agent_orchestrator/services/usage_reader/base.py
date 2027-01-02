"""What a transcript reader returns, whatever the provider."""

from __future__ import annotations

from dataclasses import astuple, dataclass, replace
from datetime import datetime
from typing import Optional, Tuple

# Far above any real count, far below SQLite's integer limit.
MAX_TOKENS = 2**53


@dataclass(frozen=True)
class TokenCounts:
    """The token counts of one request, valid once built. ``None`` is unknown, not zero.

    The fields are named after their ``agent_usage`` columns.
    """

    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: Optional[int] = None
    cache_creation_input_tokens: Optional[int] = None
    reasoning_output_tokens: Optional[int] = None

    def __post_init__(self) -> None:
        if self.input_tokens is None or self.output_tokens is None:
            raise ValueError("input and output tokens are required")
        for count in astuple(self):
            # bool is an int subclass, so compare the exact type.
            if count is not None and (type(count) is not int or not 0 <= count <= MAX_TOKENS):
                raise ValueError("not a token count")

    def merged(self, other: TokenCounts) -> TokenCounts:
        """The larger of each count: the lines of one request repeat it, or grow it."""
        return TokenCounts(
            input_tokens=max(self.input_tokens, other.input_tokens),
            output_tokens=max(self.output_tokens, other.output_tokens),
            cache_read_input_tokens=_larger(
                self.cache_read_input_tokens, other.cache_read_input_tokens
            ),
            cache_creation_input_tokens=_larger(
                self.cache_creation_input_tokens, other.cache_creation_input_tokens
            ),
            reasoning_output_tokens=_larger(
                self.reasoning_output_tokens, other.reasoning_output_tokens
            ),
        )


def _larger(a: Optional[int], b: Optional[int]) -> Optional[int]:
    return max((n for n in (a, b) if n is not None), default=None)


@dataclass(frozen=True)
class UsageRow:
    """One model request, folded from the transcript lines that describe it."""

    request_key: str
    model: Optional[str]
    tokens: TokenCounts
    tool_names: Tuple[str, ...]
    observed_at: datetime
    source_path: str
    # Byte offsets just after the first and the last line folded into this row.
    first_offset: int
    source_offset: int

    def merged(self, later: UsageRow) -> UsageRow:
        """This request with a later line of it: its tool calls are new, its counts are not."""
        return replace(
            self,
            tokens=self.tokens.merged(later.tokens),
            tool_names=self.tool_names + later.tool_names,
            source_offset=later.source_offset,
        )


@dataclass(frozen=True)
class ReadResult:
    rows: Tuple[UsageRow, ...]
    # Where the next read starts: just after the last complete line.
    offset: int
    malformed: int
