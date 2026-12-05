"""One record per step attempt. Holds model and transcript text, so none of it is ever logged."""

from datetime import UTC, datetime
from typing import Any, Literal

from insights.redact import redact
from insights.schemas import (
    MAX_ERROR,
    MAX_PROMPT_MESSAGES,
    MAX_QUOTE_CHECKS,
    MAX_TRACE_RECORDS,
    MAX_TRACE_TEXT,
    MAX_TURN_ID,
    MAX_WHY,
    MAX_WORDS,
    Trace,
    TraceRecord,
)

_MAX_ITEMS = 200  # list items inside `parsed`
_MAX_KEYS = 1000  # nested dict keys, e.g. one score per turn; more turns than the context holds
_MAX_PARSED_KEYS = 50  # top level of `parsed`, the schema bound


def _clean(value: Any, limit: int = MAX_TRACE_TEXT) -> Any:
    """Redacts every string, then cuts it. In that order: a cut number could slip past redact()."""
    if isinstance(value, str):
        return redact(value)[:limit]
    if isinstance(value, dict):
        return {redact(k)[:MAX_WHY]: _clean(v, limit) for k, v in list(value.items())[:_MAX_KEYS]}
    if isinstance(value, list):
        return [_clean(v, limit) for v in value[:_MAX_ITEMS]]
    return value


class TraceLog:
    def __init__(self, call_uuid: str) -> None:
        self.call_uuid = call_uuid
        self.started_at = datetime.now(UTC)
        self.records: list[TraceRecord] = []

    def add(self, **fields: Any) -> None:
        """Takes the TraceRecord fields, not a record: over-long values must be cut before it is built."""
        if len(self.records) >= MAX_TRACE_RECORDS:
            return
        fields["model"] = _clean(fields["model"], MAX_WHY)
        if fields["prompt"] is not None:
            fields["prompt"] = _clean(fields["prompt"][:MAX_PROMPT_MESSAGES])
        fields["reply"] = _clean(fields["reply"])
        if fields["parsed"] is not None:
            fields["parsed"] = _clean(dict(list(fields["parsed"].items())[:_MAX_PARSED_KEYS]))
        fields["error"] = _clean(fields["error"], MAX_ERROR)
        limits = {"turn": MAX_TURN_ID, "words": MAX_WORDS, "why": MAX_WHY, "ok": 0}
        fields["quote_checks"] = [
            {k: _clean(v, limits[k]) for k, v in dict(c).items()}
            for c in fields["quote_checks"][:MAX_QUOTE_CHECKS]
        ]
        self.records.append(TraceRecord(**fields))

    def build(self, result: Literal["ready", "failed"]) -> Trace:
        return Trace(
            call_uuid=self.call_uuid, started_at=self.started_at, result=result, records=self.records
        )
