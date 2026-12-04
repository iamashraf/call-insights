"""Runs one analysis step: at most two model calls, each traced."""

import json
import logging
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime

import httpx
from insights import clients
from insights.schemas import MAX_ERROR, MAX_WHY, QuoteCheck, StepName
from pydantic import BaseModel, ValidationError

from insights_worker import quotes
from insights_worker.trace import TraceLog

logger = logging.getLogger(__name__)

_REPLY_ROOM = 1024  # tokens
_MAX_LISTED = 10  # errors or failed quotes named in a retry


class ModelQuote(BaseModel):
    turn: str
    words: str


Needed = list[tuple[str, str]]  # (turn id, words) a reply must prove; ("", "") means one is missing


def _schema_error(e: ValidationError) -> str:
    """Places and messages only. `loc` can hold model keys: for the trace and the retry, never a log."""
    errors = e.errors(include_input=False, include_url=False, include_context=False)
    return "; ".join(
        f"{'.'.join(map(str, x['loc'])) or 'reply'}: {x['msg']}" for x in errors[:_MAX_LISTED]
    )[:MAX_ERROR]


def _quote_feedback(failed: list[QuoteCheck]) -> str:
    lines = [f"- turn {c.turn!r}, words {c.words[:MAX_WHY]!r}: {c.why}" for c in failed[:_MAX_LISTED]]
    return (
        "These quotes failed the check:\n"
        + "\n".join(lines)
        + "\nCopy the exact words from one turn and give that turn's id. Reply again with only the JSON."
    )


async def run_step[T: BaseModel](
    step: StepName,
    system: str,
    transcript: list[dict[str, str]],
    schema: type[T],
    log: TraceLog,
    needed: Callable[[T], Needed] = lambda _: [],
) -> T | None:
    """The reply, whose quotes may still fail the check. None if no attempt gave a usable reply."""
    texts = [turn["text"] for turn in transcript]
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": "Transcript (JSON data):\n" + json.dumps(transcript)},
    ]
    extra: list[dict[str, str]] = []
    usable: T | None = None
    for attempt in (1, 2):
        prompt = [*messages, *extra]
        started_at, started = datetime.now(UTC), time.monotonic()
        reply: clients.ChatReply | None = None
        parsed: T | None = None
        checks: list[QuoteCheck] = []
        error: str | None = None  # for the trace
        failure: str | None = None  # a class name, for the log
        too_long = False
        try:
            reply = await clients.chat(prompt, schema)
        except (clients.LLMOutputError, httpx.HTTPError) as e:
            error = failure = type(e).__name__
        # shortcut: Ollama truncates silently; this margin guesses the reply room. Count tokens before
        # sending if calls get that long.
        if reply and (reply.prompt_tokens or 0) >= clients.NUM_CTX - _REPLY_ROOM:
            too_long = True
            error, failure = "transcript too long for the model context", "ContextLimit"
        elif reply:
            try:
                parsed = schema.model_validate_json(reply.content)
            except ValidationError as e:
                error, failure = _schema_error(e), type(e).__name__
                extra = [{"role": "user", "content": f"The reply did not match the schema: {error}\n"
                          "Reply again with only JSON that matches it."}]  # fmt: skip
        if parsed is not None:
            usable = parsed
            checks = [quotes.check(turn, words, texts) for turn, words in needed(parsed)]
            failed = [c for c in checks if not c.ok]
            if failed:
                failure = "QuoteMismatch"
                extra = [{"role": "user", "content": _quote_feedback(failed)}]
        log.add(
            step=step,
            attempt=attempt,
            model=os.environ.get("OLLAMA_MODEL", "unknown"),
            prompt=prompt,
            reply=reply.content if reply else None,
            parsed=parsed.model_dump(mode="json") if parsed is not None else None,
            started_at=started_at,
            duration_ms=int((time.monotonic() - started) * 1000),
            prompt_tokens=reply.prompt_tokens if reply else None,
            reply_tokens=reply.reply_tokens if reply else None,
            quote_checks=checks,
            counts={},
            error=error,
        )
        if failure is None:
            break
        logger.warning("step %s attempt %d failed: %s", step, attempt, failure)
        if too_long:
            break
    return usable
