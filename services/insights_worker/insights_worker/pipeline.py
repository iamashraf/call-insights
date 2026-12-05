"""Post-call analysis (spec B.6.5): ASR, redaction, tone, seven model steps, derived numbers."""

import asyncio
import logging
import os
import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime

from insights import clients, tone, vad
from insights.analysis import SCORECARD
from insights.redact import redact
from insights.schemas import (
    AgentTone,
    CallerSentiment,
    CallerTone,
    Findings,
    Insights,
    KeyMoment,
    Metadata,
    Models,
    OutcomeFinding,
    ReasonFinding,
    ReviewReason,
    ScoreFinding,
    SentimentLabel,
    Speaker,
    StepName,
    Tone,
    ToneTextMismatch,
    TraceStep,
    Turn,
)

from insights_worker import audio, steps
from insights_worker.trace import TraceLog

logger = logging.getLogger(__name__)

MERGE_GAP_S = 1.0
MAX_FAILED_IN_A_ROW = 3  # whisper is down or hung: stop instead of timing out on every utterance
MAX_SKIPPED = 0.10  # share of utterances that may be skipped before the transcript counts as broken
MIN_ASR_BYTES = 32000  # 1 s at 16 kHz s16le; some whisper builds return nothing for shorter audio
MIN_TONE_S = 1.0
TONE_TIMEOUT_S = 120.0  # per clip; a hung model must not hold the queue
THRESHOLD = 0.25  # sentiment label and trajectory dead band
MISMATCH_TONES = {"angry", "sad", "disgusted"}
# Empty, or exactly one whisper marker such as [BLANK_AUDIO], (music) or *sighs*.
_NON_SPEECH = re.compile(r"\s*(\[[^\[\]]*\]|\([^()]*\)|\*[^*]*\*)?\s*")

@dataclass
class _Piece:
    t: float
    end: float
    speaker: Speaker
    text: str


def utterances(pcm: bytes) -> list[tuple[float, bytes]]:
    """(start_s, pcm) speech stretches of one channel, cut as the live path cuts them."""
    segmenter = vad.Segmenter()
    return segmenter.feed(pcm) + segmenter.flush()


@dataclass
class _Asr:
    sent: int = 0
    failed: int = 0
    in_a_row: int = 0
    error: Exception | None = None

    def fail(self, why: str) -> RuntimeError:
        # Class only, raised `from None`: a whisper error text can quote the transcript; this is logged.
        return RuntimeError(f"{why}; last error {type(self.error).__name__}")


async def _transcribe(speaker: Speaker, pcm: bytes, asr: _Asr) -> list[_Piece]:
    """Pieces of one channel. An utterance that fails twice is skipped and counted in `asr`."""
    # One whisper request per utterance: on a whole channel whisper invents text in long
    # silences and misplaces segment times.
    pieces: list[_Piece] = []
    for start, utt in await asyncio.to_thread(utterances, pcm):
        asr.sent += 1
        wav = audio.wav_bytes(utt.ljust(MIN_ASR_BYTES, b"\0"))
        for attempt in (1, 2):
            try:
                # Raw text; redaction runs after merging so numbers split across segments are caught.
                segments = await clients.transcribe(wav, redacted=False)
                break
            except Exception as e:  # noqa: BLE001 - one bad utterance must not lose the call
                logger.warning("whisper attempt %d failed at %.2f s: %s", attempt, start, type(e).__name__)
                asr.error = e
        else:
            asr.failed += 1
            asr.in_a_row += 1
            if asr.in_a_row >= MAX_FAILED_IN_A_ROW:
                raise asr.fail(f"{asr.in_a_row} utterances in a row failed transcription") from None
            continue
        asr.in_a_row = 0
        length = len(utt) / 32000  # segment times past the real audio fall in the padding
        pieces += [
            _Piece(start + min(max(s.start, 0), length), start + min(max(s.end, s.start, 0), length),
                   speaker, s.text.strip())
            for s in segments
            if not _NON_SPEECH.fullmatch(s.text)
        ]
    return pieces


def _merge(pieces: list[_Piece]) -> list[_Piece]:
    turns: list[_Piece] = []
    for p in sorted(pieces, key=lambda p: p.t):
        last = turns[-1] if turns else None
        if last and last.speaker == p.speaker and p.t - last.end <= MERGE_GAP_S:
            last.end = max(last.end, p.end)
            last.text += " " + p.text
        else:
            turns.append(p)
    for turn in turns:
        turn.text = redact(turn.text)
    return turns


def _label(score: float) -> SentimentLabel:
    return "positive" if score > THRESHOLD else "negative" if score < -THRESHOLD else "neutral"


def _mean(values: list[float]) -> float:
    return round(sum(values) / len(values), 3) if values else 0.0


def caller_sentiment(scores: list[float]) -> CallerSentiment:
    third = max(1, len(scores) // 3)
    start, end = _mean(scores[:third]), _mean(scores[-third:])
    change = end - start
    return CallerSentiment(
        start=start,
        end=end,
        overall=_mean(scores),
        trajectory="improved" if change > THRESHOLD else "worsened" if change < -THRESHOLD else "flat",
    )


def _tones(turns: list[Turn], speaker: Speaker) -> tuple[Tone, dict[Tone, float]]:
    counts = Counter(t.tone for t in turns if t.speaker == speaker and t.tone != "unknown")
    if not counts:
        return "unknown", {}
    total = counts.total()
    return counts.most_common(1)[0][0], {name: round(n / total, 3) for name, n in counts.items()}


def needs_review(
    findings: Findings, sentiment: CallerSentiment, mismatches: list[ToneTextMismatch]
) -> list[ReviewReason]:
    outcome = findings.outcome
    reasons: list[tuple[ReviewReason, bool]] = [
        ("outcome_unresolved", outcome.value == "unresolved"),
        ("outcome_abandoned", outcome.value == "abandoned"),
        ("outcome_unsupported", outcome.evidence == "unsupported"),
        ("outcome_failed", outcome.evidence == "failed"),
        ("caller_ends_negative", sentiment.end < -THRESHOLD),
        ("sentiment_worsened", sentiment.trajectory == "worsened"),
        ("tone_words_disagree", bool(mismatches)),
    ]
    return [reason for reason, hit in reasons if hit]


def _record(
    log: TraceLog, step: TraceStep, model: str, started_at: datetime, started: float,
    counts: dict[str, int], error: str | None = None,
) -> None:  # fmt: skip
    log.add(
        step=step, attempt=1, model=model, prompt=None, reply=None, parsed=None, started_at=started_at,
        duration_ms=int((time.monotonic() - started) * 1000), prompt_tokens=None, reply_tokens=None,
        quote_checks=[], counts=counts, error=error,
    )  # fmt: skip


def _no_speech() -> tuple[str, Findings]:
    return "No speech was detected on this call.", Findings(
        reason=ReasonFinding(evidence="not_found", quotes=[], category=None, text=""),
        outcome=OutcomeFinding(evidence="no_line", quotes=[], value="abandoned"),
        next_steps=[],
        key_moments=[],
        scorecard=[
            ScoreFinding(evidence="not_applicable", quotes=[], item=item.id, answer="not_applicable")
            for item in SCORECARD
        ],
        failed_steps=[],
        needs_review=[],
    )


async def _findings(
    transcript: list[dict[str, str]], turns: list[Turn], log: TraceLog
) -> tuple[str | None, Findings]:
    """Steps 2 to 7, one at a time. A failed step is listed and leaves the others."""
    texts = [turn["text"] for turn in transcript]
    failed: list[StepName] = []
    summary = await steps.summary(transcript, log)
    reason = await steps.reason(transcript, texts, log)
    outcome = await steps.outcome(transcript, texts, log)
    next_steps = await steps.next_steps(transcript, texts, log)
    moments = await steps.key_moments(transcript, texts, turns, log)
    scorecard = await steps.scorecard(transcript, texts, log)
    for step, gone in [
        ("summary", summary is None), ("reason", reason.evidence == "failed"),
        ("outcome", outcome.evidence == "failed"), ("next_steps", next_steps is None),
        ("key_moments", moments is None), ("scorecard", scorecard[0].evidence == "failed"),
    ]:  # fmt: skip
        if gone:
            failed.append(step)  # type: ignore[arg-type]
    return summary, Findings(
        reason=reason,
        outcome=outcome,
        next_steps=next_steps or [],
        key_moments=moments or [],
        scorecard=scorecard,
        failed_steps=failed,
        needs_review=[],
    )


async def analyze(meta: Metadata, baseline_wav: bytes, log: TraceLog) -> Insights:
    started = time.monotonic()
    channels: dict[Speaker, bytes] = dict(
        zip(("caller", "agent"), await asyncio.to_thread(audio.split_stereo, baseline_wav), strict=True)
    )
    step_at, step_started = datetime.now(UTC), time.monotonic()
    pieces: list[_Piece] = []
    asr = _Asr()
    try:
        for speaker, pcm in channels.items():  # one at a time: the Mac's GPU is shared
            pieces += await _transcribe(speaker, pcm, asr)
        # A transcript with gaps is not published as complete.
        if asr.failed > MAX_SKIPPED * asr.sent:
            raise asr.fail(f"{asr.failed} of {asr.sent} utterances failed transcription") from None
    except Exception as e:
        counts = {"utterances": asr.sent, "failed": asr.failed}
        _record(log, "transcription", "whisper.cpp", step_at, step_started, counts, type(e).__name__)
        raise
    merged = _merge(pieces)
    counts = {"utterances": asr.sent, "failed": asr.failed, "turns": len(merged)}
    _record(log, "transcription", "whisper.cpp", step_at, step_started, counts)

    use_tone = tone.ready()
    if not use_tone:
        logger.warning("tone model not ready; tones are unknown", extra={"call_uuid": meta.call_uuid})

    step_at, step_started = datetime.now(UTC), time.monotonic()
    tones: list[tuple[Tone, float]] = []
    clips, tone_error = 0, None
    for p in merged:
        result: tuple[Tone, float] = ("unknown", 0.0)
        if use_tone and p.end - p.t >= MIN_TONE_S:
            clips += 1
            if tone_error is None:
                clip = audio.clip(channels[p.speaker], p.t, p.end)
                try:
                    result = await asyncio.wait_for(tone.classify_async(clip), TONE_TIMEOUT_S)
                except TimeoutError:
                    # The one tone thread is still busy, so every later clip would time out too.
                    tone_error = "TimeoutError"
                    logger.warning("tone timed out; tones are unknown", extra={"call_uuid": meta.call_uuid})
        tones.append(result)
    unknown = sum(name == "unknown" for name, _ in tones)
    counts = {"clips": clips, "unknown": unknown}
    _record(log, "tone", tone.MODEL_NAME, step_at, step_started, counts, tone_error)

    # Unfiltered, so turn id tN is position N in `turns` (quotes map back by position).
    transcript = [
        {"id": f"t{i}", "speaker": p.speaker, "tone": tones[i][0], "text": p.text}
        for i, p in enumerate(merged)
    ]
    scores = await steps.sentiment(transcript, log) if merged else []
    turns = [
        Turn(
            t=round(p.t, 2),
            end=round(p.end, 2),
            speaker=p.speaker,
            text=p.text,
            sentiment=scores[i],
            label=_label(scores[i]),
            tone=tones[i][0],
            tone_conf=round(tones[i][1], 3),
        )
        for i, p in enumerate(merged)
    ]
    summary, findings = await _findings(transcript, turns, log) if merged else _no_speech()
    sentiment = caller_sentiment([t.sentiment for t in turns if t.speaker == "caller"])
    mismatches = [
        ToneTextMismatch(t=t.t, text=t.text, text_label=t.label, tone=t.tone)
        for t in turns
        if t.speaker == "caller" and t.label != "negative" and t.tone in MISMATCH_TONES and t.tone_conf >= 0.6
    ]
    findings.needs_review = needs_review(findings, sentiment, mismatches)
    dominant, distribution = _tones(turns, "caller")
    return Insights(
        call_uuid=meta.call_uuid,
        source=meta.source,
        summary=summary,
        reason=findings.reason.text if findings.reason.category else "unknown",
        outcome=findings.outcome.value,
        next_steps=[s.text for s in findings.next_steps],
        caller_sentiment=sentiment,
        caller_tone=CallerTone(dominant=dominant, distribution=distribution),
        agent_tone=AgentTone(dominant=_tones(turns, "agent")[0]),
        tone_text_mismatches=mismatches,
        key_moments=[
            KeyMoment(t=m.t, type=m.type, note=m.note) for m in findings.key_moments if m.t is not None
        ],
        turns=turns,
        models=Models(asr="whisper.cpp", llm=os.environ.get("OLLAMA_MODEL", "unknown"), tone=tone.MODEL_NAME),
        processing_ms=int((time.monotonic() - started) * 1000),
        findings=findings,
    )
