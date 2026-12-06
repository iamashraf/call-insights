import sqlite3
from pathlib import Path

from api.db import Call, Store
from insights.storage import call_prefix

UUID = "0b6f9a52-1111-4222-8333-444455556666"
# An older calls table, without the columns added since.
OLD = """
CREATE TABLE calls (
    uuid VARCHAR NOT NULL, source VARCHAR NOT NULL, caller VARCHAR NOT NULL, callee VARCHAR NOT NULL,
    started_at VARCHAR NOT NULL, ended_at VARCHAR, duration FLOAT, status VARCHAR NOT NULL,
    outcome VARCHAR, overall_sentiment FLOAT, dominant_tone VARCHAR, summary_short VARCHAR,
    storage_prefix VARCHAR NOT NULL, summary VARCHAR, PRIMARY KEY (uuid)
);
CREATE INDEX ix_calls_started_at ON calls (started_at);
"""


def test_old_database_keeps_its_rows_and_gains_columns(tmp_path: Path) -> None:
    path = tmp_path / "api.db"
    old = (UUID, "softphone", "1000", "2000", "2026-12-01T10:00:00Z", None, 60.0, "ready", "resolved",
           0.5, "neutral", "kept", "2026/12/01/x", "all of it")  # fmt: skip
    with sqlite3.connect(path) as db:
        db.executescript(OLD)
        db.execute("INSERT INTO calls VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", old)

    url = f"sqlite:///{path}"
    Store(url, call_prefix)
    store = Store(url, call_prefix)  # twice: idempotent

    with sqlite3.connect(path) as db:
        columns = [r[1] for r in db.execute("PRAGMA table_info(calls)")]
        rows = db.execute("SELECT * FROM calls").fetchall()
    assert sorted(columns) == sorted(c.name for c in Call.__table__.columns)  # type: ignore[attr-defined]
    assert len(rows) == 1 and rows[0][: len(old)] == old and set(rows[0][len(old) :]) == {None}
    row = store.get(UUID)
    assert row is not None and row.summary_short == "kept" and row.analysis_version is None
    assert [c.uuid for c in store.ready_calls()] == [UUID]
