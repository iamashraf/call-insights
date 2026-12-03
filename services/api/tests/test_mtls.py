"""Real TLS against a real uvicorn server with a throwaway CA."""

import datetime
import socket
import ssl
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from api.mtls import internal_config
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastapi import FastAPI, Request
from uvicorn import Server


def issue(
    directory: Path,
    name: str,
    ca: tuple[x509.Certificate, ec.EllipticCurvePrivateKey] | None,
    *,
    dns: str | None = None,
    filename: str | None = None,
) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca[0].subject if ca else subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=ca is None, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
    )
    signer = ca[1] if ca else key
    builder = builder.add_extension(
        x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()), critical=False
    )
    if ca:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(dns or name), x509.DNSName("localhost")]),
            critical=False,
        ).add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH]),
            critical=False,
        )
    else:
        builder = builder.add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True
        )
    cert = builder.sign(signer, hashes.SHA256())
    (directory / f"{filename or name}.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (directory / f"{filename or name}.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert, key


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> Path:
    d = tmp_path_factory.mktemp("pki")
    ca = issue(d, "ca", None)
    for name in ("api", "rec-controller", "tap-receiver", "insights-worker", "freeswitch"):
        issue(d, name, ca)
    issue(d, "rec-controller", ca, dns="freeswitch", filename="cn-only")
    issue(d, "freeswitch", ca, dns="rec-controller", filename="san-only")
    other = issue(d, "otherca", None)
    stranger = d / "stranger"
    stranger.mkdir()
    issue(stranger, "rec-controller", other)
    return d


@pytest.fixture(scope="module")
def port(pki: Path) -> Iterator[int]:
    app = FastAPI()
    hits: list[int] = []

    @app.get("/ping")
    def ping() -> int:
        hits.append(1)
        return len(hits)

    @app.get("/whoami")
    def whoami(request: Request) -> str:
        return str(request.scope.get("client_name"))

    config = internal_config(
        app,
        certfile=pki / "api.crt",
        keyfile=pki / "api.key",
        cafile=pki / "ca.crt",
        host="127.0.0.1",
        port=0,
    )
    server = Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield server.servers[0].sockets[0].getsockname()[1]
    server.should_exit = True
    thread.join(5)


def get(pki: Path, port: int, cert: Path | None) -> int:
    """Returns how many requests the app has served."""
    ctx = ssl.create_default_context(cafile=str(pki / "ca.crt"))
    if cert:
        ctx.load_cert_chain(f"{cert}.crt", f"{cert}.key")
    with httpx.Client(verify=ctx, timeout=3) as client:
        return int(client.get(f"https://localhost:{port}/ping").raise_for_status().text)


@pytest.mark.parametrize("name", ["rec-controller", "tap-receiver", "insights-worker"])
def test_listed_clients_are_served(pki: Path, port: int, name: str) -> None:
    assert get(pki, port, pki / name) >= 1


@pytest.mark.parametrize(
    "cert", ["freeswitch", "api", "cn-only", "san-only", "stranger/rec-controller", None]
)
def test_everyone_else_is_refused(pki: Path, port: int, cert: str | None) -> None:
    with pytest.raises((httpx.TransportError, ssl.SSLError, OSError)):
        get(pki, port, pki / cert if cert else None)


def test_refused_client_request_never_reaches_the_app(pki: Path, port: int) -> None:
    before = get(pki, port, pki / "rec-controller")
    ctx = ssl.create_default_context(cafile=str(pki / "ca.crt"))
    ctx.load_cert_chain(pki / "freeswitch.crt", pki / "freeswitch.key")
    for _ in range(5):
        with socket.create_connection(("127.0.0.1", port), timeout=3) as raw:
            with ctx.wrap_socket(raw, server_hostname="localhost") as s:
                try:
                    s.sendall(b"GET /ping HTTP/1.1\r\nHost: localhost\r\n\r\n")
                    assert s.recv(100) == b""
                except OSError:
                    pass
    assert get(pki, port, pki / "rec-controller") == before + 1


def test_the_app_is_told_the_verified_client_name(pki: Path, port: int) -> None:
    ctx = ssl.create_default_context(cafile=str(pki / "ca.crt"))
    ctx.load_cert_chain(pki / "tap-receiver.crt", pki / "tap-receiver.key")
    with httpx.Client(verify=ctx, timeout=3) as client:
        assert client.get(f"https://localhost:{port}/whoami").json() == "tap-receiver"
