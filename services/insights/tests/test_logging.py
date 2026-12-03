import json
import logging

import pytest
from insights.logging import setup


def test_json_lines_without_exception_message(capsys: pytest.CaptureFixture[str]) -> None:
    setup("svc")
    log = logging.getLogger("t")
    log.info("hello %s", "x", extra={"call_uuid": "u1"})
    try:
        raise ValueError("secret transcript")
    except ValueError:
        log.exception("failed")
    lines = capsys.readouterr().out.strip().splitlines()
    first, second = (json.loads(line) for line in lines)
    assert first["service"] == "svc" and first["msg"] == "hello x" and first["call_uuid"] == "u1"
    assert second["error"] == "ValueError" and "secret transcript" not in lines[1]
