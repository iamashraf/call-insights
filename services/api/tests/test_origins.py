from api.__main__ import allowed_origins


def test_allowed_origins() -> None:
    assert allowed_origins({"UI_ORIGIN": "https://a:1/, ,https://b,"}) == {"https://a:1", "https://b"}
    # The UI listens on loopback only, so the LAN address is not an origin.
    assert allowed_origins({"HOST_LAN_IP": "10.0.0.5"}) == {
        f"https://{host}:8443" for host in ("localhost", "127.0.0.1", "call-analytics.localhost")
    }
