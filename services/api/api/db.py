"""SQLite tables and the rules for applying events to them."""

from collections.abc import Callable
from datetime import datetime

from pydantic import ValidationError
from sqlmodel import Field, Session, SQLModel, col, create_engine, select

from api import models as m


class Call(SQLModel, table=True):
    __tablename__ = "calls"
    uuid: str = Field(primary_key=True)
    source: str = "unknown"
    caller: str = ""
    callee: str = ""
    started_at: str = Field(index=True)
    ended_at: str | None = None
    duration: float | None = None
    status: str = "in_progress"
    outcome: str | None = None
    overall_sentiment: float | None = None
    dominant_tone: str | None = None
    summary_short: str | None = None
    storage_prefix: str
    summary: str | None = None


class Turn(SQLModel, table=True):
    __tablename__ = "live_turns"
    call_uuid: str = Field(primary_key=True)
    turn_id: str = Field(primary_key=True)
    t: float
    end: float
    speaker: str
    text: str
    sentiment: float | None = None
    label: str | None = None
    tone: str | None = None
    tone_conf: float | None = None


Prefix = Callable[[str, datetime], str]


# shortcut: synchronous SQLite on the event loop; move to a thread if the api ever serves many users.
class Store:
    def __init__(self, url: str, call_prefix: Prefix) -> None:
        self.engine = create_engine(url, connect_args={"check_same_thread": False})
        self.call_prefix = call_prefix
        SQLModel.metadata.create_all(self.engine)

    def get(self, uuid: str) -> Call | None:
        with Session(self.engine) as s:
            return s.get(Call, uuid)

    def calls(self, limit: int, source: str | None) -> list[Call]:
        query = select(Call).order_by(col(Call.started_at).desc()).limit(limit)
        if source is not None:
            query = query.where(Call.source == source)
        with Session(self.engine) as s:
            return list(s.exec(query))

    def turns(self, uuid: str) -> list[Turn]:
        query = select(Turn).where(Turn.call_uuid == uuid).order_by(col(Turn.t))
        with Session(self.engine) as s:
            return list(s.exec(query))

    def _call(self, s: Session, uuid: str, at: datetime) -> Call:
        """The row for uuid, creating a stub when events arrive before call_started."""
        return s.get(Call, uuid) or Call(
            uuid=uuid, started_at=m.iso(at), storage_prefix=self._prefix(uuid, at)
        )

    def _prefix(self, uuid: str, started_at: datetime) -> str:
        return self.call_prefix(uuid, started_at).rstrip("/")

    def apply(self, event: m.Event) -> None:
        with Session(self.engine) as s:
            call = self._call(s, event.call_uuid, event.at)
            finished = call.status in ("ready", "failed")
            match event:
                case m.CallStartedEvent(data=d):
                    call.source, call.caller, call.callee = d.source, d.caller, d.callee
                    call.started_at = m.iso(d.started_at)
                    if not finished:
                        call.storage_prefix = self._prefix(call.uuid, d.started_at)
                case m.CallEndedEvent(data=d):
                    call.ended_at, call.duration = m.iso(d.ended_at), d.duration_s
                    if not finished:
                        call.status = "processing"
                case m.InsightsReadyEvent():
                    call.status = "ready"
                case m.InsightsFailedEvent():
                    # A failed rerun leaves the earlier results in place.
                    if call.status != "ready":
                        call.status = "failed"
                case m.SummaryUpdatedEvent(data=d):
                    call.summary = d.summary
                case m.UtteranceEvent(data=d):
                    key = (call.uuid, str(d.turn_id))
                    turn = s.get(Turn, key) or Turn(
                        call_uuid=key[0], turn_id=key[1], t=d.t, end=d.end, speaker=d.speaker, text=d.text
                    )
                    # A redelivery keeps its scores; other words under the same id do not inherit them.
                    if (turn.speaker, turn.text) != (d.speaker, d.text):
                        turn.sentiment = turn.label = turn.tone = turn.tone_conf = None
                    turn.t, turn.end, turn.speaker, turn.text = d.t, d.end, d.speaker, d.text
                    s.add(turn)
                case m.TurnScoredEvent(data=d):
                    scored = s.get(Turn, (call.uuid, str(d.turn_id)))
                    if scored:
                        scored.sentiment, scored.label = d.sentiment, d.label
                        scored.tone, scored.tone_conf = d.tone, d.tone_conf
                        s.add(scored)
            s.add(call)
            s.commit()

    def put_result(self, uuid: str, result: m.CallResult, meta_json: bytes | None) -> None:
        prefix = result.storage_prefix.rstrip("/")
        yyyy, mm, dd = prefix.split("/")[:3]
        with Session(self.engine) as s:
            call = s.get(Call, uuid) or Call(
                uuid=uuid, started_at=f"{yyyy}-{mm}-{dd}T00:00:00Z", storage_prefix=prefix
            )
            if call.source == "unknown" and meta_json is not None:
                try:
                    meta = m.Metadata.model_validate_json(meta_json)
                    call.source, call.caller, call.callee = meta.source, meta.caller, meta.callee
                    call.started_at, call.duration = m.iso(meta.started_at), meta.duration_s
                except ValidationError:
                    pass  # the results are still worth keeping
            call.storage_prefix = prefix
            call.status = "ready"
            call.outcome = result.outcome
            call.overall_sentiment = result.overall_sentiment
            call.dominant_tone = result.dominant_tone
            call.summary_short = result.summary_short
            s.add(call)
            s.commit()
