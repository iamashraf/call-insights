"""compose.yaml keeps containers away from the Mac's loopback (review finding 7).

Static checks on the compose file; scripts/check-loopback-isolation.sh checks a running stack.
Runs under pytest, or as `python tests/test_network_isolation.py` with only PyYAML installed.
"""

import re
from ipaddress import ip_address, ip_network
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


def test_host_route_only_on_hostlink_edge_and_modelfetch() -> None:
    assert routed() == {"edge", "hostlink", "modelfetch"}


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


FS_GROUP = ("freeswitch-egress", "freeswitch", "esl-filter", "esl-proxy", "esl-proxy-runner")


def test_edge_holds_only_the_freeswitch_namespace() -> None:
    assert [n for n in SERVICES if "edge" in networks(n)] == ["freeswitch-net"]
    for name in FS_GROUP:
        assert SERVICES[name]["network_mode"] == "service:freeswitch-net", name
    sharers = {n for n, s in SERVICES.items() if s.get("network_mode", "").startswith("service:")}
    assert sharers == set(FS_GROUP)


def test_namespace_holder_runs_nothing_privileged() -> None:
    net = SERVICES["freeswitch-net"]
    assert net["command"] == ["sleep", "infinity"]
    assert net["image"].split("@sha256:")[1]
    assert net["read_only"] is True and net["cap_drop"] == ["ALL"] and "cap_add" not in net
    assert "no-new-privileges" in net["security_opt"]
    assert not str(net["user"]).startswith("0")
    assert net["networks"]["internal"] == {"ipv4_address": "172.31.250.10", "aliases": ["freeswitch"]}


def test_published_ports_unchanged() -> None:
    published = {n: s["ports"] for n, s in SERVICES.items() if "ports" in s}
    assert published == {
        "kamailio": ["5061:5061/tcp"],
        "freeswitch-net": ["16384-16484:16384-16484/udp"],
        "ui": ["127.0.0.1:8443:8443/tcp"],
    }


def test_only_the_egress_sidecar_has_a_capability() -> None:
    added = {n: s["cap_add"] for n, s in SERVICES.items() if "cap_add" in s}
    assert added == {"freeswitch-egress": ["NET_ADMIN"]}
    for name, svc in SERVICES.items():
        assert svc["cap_drop"] == ["ALL"], name
        assert "no-new-privileges" in svc["security_opt"], name
        assert "privileged" not in svc, name


def test_egress_sidecar_is_one_shot_and_minimal() -> None:
    egress = SERVICES["freeswitch-egress"]
    assert "ports" not in egress and "networks" not in egress
    assert egress["read_only"] is True
    assert egress["restart"] == "on-failure"
    assert egress["volumes"] == ["freeswitch-egress:/run/egress"]
    assert "freeswitch-egress:/run/egress:ro" in SERVICES["freeswitch"]["volumes"]


def test_egress_rules_block_the_host_side_and_keep_replies() -> None:
    script = (ROOT / "freeswitch/egress/apply.sh").read_text()
    rules = re.findall(r'echo "\s+([^"]*)"', script)
    order = [r for r in rules if r.endswith((" accept", " reject"))]
    assert "ct state established,related accept" in order[0]
    assert any("192.168.127.0/24, 169.254.0.0/16 } reject" in r for r in order)
    assert any("$gw reject" in r for r in order)
    assert "127.0.0.0/8" not in script
    assert script.index("nft -f -") < script.index('mv "$ready.tmp" "$ready"')


def test_freeswitch_waits_for_the_egress_block() -> None:
    entry = (ROOT / "freeswitch/entrypoint.sh").read_text()
    assert entry.index("EGRESS_READY") < entry.index('exec "$FREESWITCH"')
    assert "readlink /proc/self/ns/net" in entry


def test_model_fetch_is_a_minimal_one_shot_alone_on_its_network() -> None:
    fetch = SERVICES["model-fetch"]
    assert [n for n in SERVICES if "modelfetch" in networks(n)] == ["model-fetch"]
    assert networks("model-fetch") == {"modelfetch"}
    assert fetch["command"] == ["python", "-m", "insights.tone"]
    assert fetch["restart"] == "no"
    assert fetch["volumes"] == ["model-cache:/cache"]
    assert fetch["environment"] == {"MODELSCOPE_CACHE": "/cache/modelscope"}
    assert fetch["image"] == SERVICES["tap-receiver"]["image"]
    assert "ports" not in fetch and "secrets" not in fetch and "cap_add" not in fetch
    assert fetch["read_only"] is True and fetch["cap_drop"] == ["ALL"]
    assert "no-new-privileges" in fetch["security_opt"]
    assert int(str(fetch["user"]).split(":")[0]) != 0


def test_workers_share_the_cache_and_do_not_depend_on_model_fetch() -> None:
    # podman will not start or restart a container whose dependency has exited, so a depends_on on
    # the one-shot model-fetch would keep a crashed worker down.
    for name in WORKERS:
        svc = SERVICES[name]
        assert "depends_on" not in svc, name
        assert "model-cache:/cache" in svc["volumes"], name
        assert svc["environment"]["MODELSCOPE_CACHE"] == "/cache/modelscope", name


def test_make_up_runs_model_fetch_before_starting_the_stack() -> None:
    make = (ROOT / "Makefile").read_text()
    recipe = re.search(r"^up:.*\n((?:\t.*\n)+)", make, re.M)
    assert recipe, "no up target"
    steps = recipe[1]
    assert steps.index("run --rm model-fetch") < steps.index("up -d")


def test_static_ips_are_outside_the_dynamic_range() -> None:
    static = [
        (net, ip_address(cfg["ipv4_address"]))
        for svc in SERVICES.values()
        if isinstance(svc.get("networks"), dict)
        for net, cfg in svc["networks"].items()
        if cfg and "ipv4_address" in cfg
    ]
    assert {str(ip) for _, ip in static} == {"172.31.250.5", "172.31.250.10"}
    for net, ip in static:
        [pool] = COMPOSE["networks"][net]["ipam"]["config"]
        subnet, dynamic = ip_network(pool["subnet"]), ip_network(pool["ip_range"])
        assert dynamic.subnet_of(subnet)
        assert ip in subnet and ip not in dynamic, (net, ip)


def test_live_check_uses_the_fixed_egress_image_name() -> None:
    # The image name is set in compose.yaml, not derived from the project, so PROJECT must not change it.
    script = (ROOT / "scripts/check-loopback-isolation.sh").read_text()
    assert SERVICES["freeswitch-egress"]["image"] in script
    assert "localhost/$P-" not in script


if __name__ == "__main__":
    for test in [v for k, v in dict(globals()).items() if k.startswith("test_")]:
        test()
        print("ok  ", test.__name__)
