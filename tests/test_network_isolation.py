"""compose.yaml keeps containers away from the Mac's loopback (review finding 7).

Static checks on the compose file; scripts/check-loopback-isolation.sh checks a running stack.
Runs under pytest, or as `python tests/test_network_isolation.py` with only PyYAML installed.
"""

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).parents[1]
COMPOSE = yaml.safe_load((ROOT / "compose.yaml").read_text())
SERVICES: dict[str, dict[str, Any]] = COMPOSE["services"]
WORKERS = ("tap-receiver", "insights-worker")


def networks(name: str) -> set[str]:
    nets = SERVICES[name].get("networks") or {}
    return set(nets) if isinstance(nets, dict | list) else set()


def routed() -> set[str]:
    return {n for n, d in COMPOSE["networks"].items() if (d or {}).get("internal") is not True}


def test_host_route_only_on_hostlink_and_edge() -> None:
    assert routed() == {"edge", "hostlink"}


def test_models_network_holds_only_the_workers_and_the_relay() -> None:
    assert COMPOSE["networks"]["models"]["internal"] is True
    assert {n for n in SERVICES if "models" in networks(n)} == {*WORKERS, "host-relay"}


def test_workers_have_no_route_out_and_use_the_relay() -> None:
    for name in WORKERS:
        svc = SERVICES[name]
        assert networks(name) == {"internal", "models"}, name
        assert not networks(name) & routed(), name
        assert "network_mode" not in svc, name
        env = svc["environment"]
        assert env["OLLAMA_URL"] == "https://host-proxy:9443/ollama", name
        assert env["WHISPER_URL"] == "https://host-proxy:9443/whisper", name


def test_no_service_names_the_host_gateway() -> None:
    for name, svc in SERVICES.items():
        if name != "host-relay":
            assert "host.containers.internal" not in yaml.safe_dump(svc), name


def test_relay_is_the_only_host_proxy_and_alone_on_hostlink() -> None:
    relay = SERVICES["host-relay"]
    assert relay["networks"]["models"]["aliases"] == ["host-proxy"]
    assert networks("host-relay") == {"models", "hostlink"}
    assert [n for n in SERVICES if "hostlink" in networks(n)] == ["host-relay"]
    others = [n for n, s in SERVICES.items() if "host-proxy" in yaml.safe_dump(s.get("networks") or {})]
    assert others == ["host-relay"]


def test_relay_hardening() -> None:
    relay = SERVICES["host-relay"]
    assert "ports" not in relay
    assert relay["read_only"] is True
    assert relay["cap_drop"] == ["ALL"]
    assert "cap_add" not in relay
    assert "no-new-privileges" in relay["security_opt"]
    uid = str(relay["user"]).split(":")[0]
    assert uid.isdigit() and int(uid) != 0


def test_relay_forwards_only_9443_to_the_host() -> None:
    conf = (ROOT / "host-relay/nginx.conf").read_text()
    assert conf.count("listen ") == 1 and "listen 9443;" in conf
    assert conf.count("proxy_pass ") == 1 and "proxy_pass host.containers.internal:9443;" in conf
    assert "http {" not in conf
    containerfile = (ROOT / "host-relay/Containerfile").read_text()
    assert "rm -f /bin/busybox" in containerfile
    assert containerfile.splitlines()[0].split("@sha256:")[1]


if __name__ == "__main__":
    for test in [v for k, v in dict(globals()).items() if k.startswith("test_")]:
        test()
        print("ok  ", test.__name__)
