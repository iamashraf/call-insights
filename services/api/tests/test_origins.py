import sys
from unittest.mock import MagicMock

import pytest


def test_allowed_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    # __main__ imports the shared package, which these tests do not need.
    for name in ("logging", "redact", "schemas", "storage", "tls"):
        monkeypatch.setitem(sys.modules, f"insights.{name}", MagicMock())
    from api.__main__ import allowed_origins

    assert allowed_origins({"UI_ORIGIN": "https://a:1/, ,https://b,"}) == {"https://a:1", "https://b"}
    assert allowed_origins({"HOST_LAN_IP": "10.0.0.5"}) == {
        f"https://{host}:8443" for host in ("localhost", "127.0.0.1", "10.0.0.5")
    }
