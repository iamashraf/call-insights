import datetime as dt
import socket
import ssl
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from insights import tls

Pki = dict[str, tuple[Path, Path]]


def _make(
    d: Path,
    name: str,
    issuer: tuple[x509.Certificate, ec.EllipticCurvePrivateKey] | None,
    sans: list[x509.GeneralName],
) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.UTC)
    b = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer[0].subject if issuer else subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True)
    )
    if sans:
        b = b.add_extension(x509.SubjectAlternativeName(sans), critical=False)
    cert = b.sign(issuer[1] if issuer else key, hashes.SHA256())
    (d / f"{name}.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (d / f"{name}.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return cert, key


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> Pki:
    d = tmp_path_factory.mktemp("pki")
    ca = _make(d, "ca", None, [])
    for name in ("server", "rec-controller", "api"):
        _make(d, name, ca, [x509.DNSName(name), x509.DNSName("localhost")])
    return {n: (d / f"{n}.crt", d / f"{n}.key") for n in ("ca", "server", "rec-controller", "api")}


async def app(scope: dict[str, object], receive: object, send: object) -> None:
    if scope["type"] != "http":
        return
    await send({"type": "http.response.start", "status": 200, "headers": []})  # type: ignore[operator]
    await send({"type": "http.response.body", "body": b"ok"})  # type: ignore[operator]


@pytest.fixture(scope="module")
def url(pki: Pki) -> Iterator[str]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            ssl_certfile=pki["server"][0],
            ssl_keyfile=pki["server"][1],
            ssl_ca_certs=str(pki["ca"][0]),
            ssl_cert_reqs=ssl.CERT_REQUIRED,
            http=tls.allowlist_protocol({"rec-controller"}),
            lifespan="off",
            log_level="critical",
        )
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.02)
    yield f"https://localhost:{sock.getsockname()[1]}/"
    server.should_exit = True
    thread.join(5)


def _ctx(pki: Pki, who: str) -> ssl.SSLContext:
    return tls.client_context(pki["ca"][0], *pki[who])


def test_allowed_client(url: str, pki: Pki) -> None:
    assert httpx.get(url, verify=_ctx(pki, "rec-controller")).text == "ok"


def test_other_client_of_same_ca_is_dropped(url: str, pki: Pki) -> None:
    with pytest.raises(httpx.HTTPError):
        httpx.get(url, verify=_ctx(pki, "api"))


def test_no_client_cert_is_refused(url: str, pki: Pki) -> None:
    ctx = ssl.create_default_context(cafile=str(pki["ca"][0]))
    with pytest.raises((httpx.HTTPError, ssl.SSLError)):
        httpx.get(url, verify=ctx)


def test_server_context_requires_client_cert(pki: Pki) -> None:
    ctx = tls.server_context(pki["ca"][0], *pki["server"])
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_server_offers_an_ecdhe_aead_suite_for_tls12(pki: Pki) -> None:
    ctx = tls.server_context(pki["ca"][0], *pki["server"])
    names = {c["name"] for c in ctx.get_ciphers() if c["protocol"] == "TLSv1.2"}
    assert any(n.startswith("ECDHE-") and ("GCM" in n or "CHACHA20" in n) for n in names)


def test_peer_allowed() -> None:
    cert = {"subject": ((("commonName", "api"),),), "subjectAltName": (("DNS", "api"), ("IP Address", "x"))}
    assert tls.peer_allowed(cert, {"api"})
    assert not tls.peer_allowed(cert, {"x"})
    assert not tls.peer_allowed(None, {"api"})
    assert not tls.peer_allowed({}, {"api"})


@pytest.mark.parametrize(("cn", "san"), [("api", "other"), ("other", "api"), (None, "api"), ("api", None)])
def test_peer_name_needs_the_cn_to_be_a_dns_san(cn: str | None, san: str | None) -> None:
    cert = {
        "subject": ((("commonName", cn),),) if cn else (),
        "subjectAltName": (("DNS", san),) if san else (),
    }
    assert tls.peer_name(cert) is None
    assert not tls.peer_allowed(cert, {"api"})
