"""JSON-lines logging. Logs carry IDs, never content."""

import json
import logging
import sys
import traceback
from datetime import UTC, datetime


class _JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname.lower(),
            "service": self.service,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if call_uuid := getattr(record, "call_uuid", None):
            out["call_uuid"] = str(call_uuid)
        if record.exc_info and record.exc_info[0]:
            # The exception message is left out: it can quote transcripts or request bodies.
            out["error"] = record.exc_info[0].__name__
            out["trace"] = [
                f"{f.filename}:{f.lineno} {f.name}" for f in traceback.extract_tb(record.exc_info[2])
            ]
        return json.dumps(out)


def setup(service: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonFormatter(service))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # httpx logs full URLs at INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)
