"""mTLS contexts and client-name enforcement. Defaults are the contract's /run/secrets files."""

import asyncio
import ssl
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

SECRETS = Path("/run/secrets")
CA, CERT, KEY = SECRETS / "ca.crt", SECRETS / "tls.crt", SECRETS / "tls.key"


def server_context(ca: Path = CA, cert: Path = CERT, key: Path = KEY) -> ssl.SSLContext:
    """TLS server that requires a client certificate from our CA. Also check peer_allowed()."""
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=ca)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def client_context(ca: Path = CA, cert: Path = CERT, key: Path = KEY) -> ssl.SSLContext:
    """TLS client that trusts only our CA and presents this service's certificate."""
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=ca)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx


def peer_name(peercert: Mapping[str, Any] | None) -> str | None:
    """The service a verified peer certificate (SSLObject.getpeercert()) names.

    That is its CN, which must also be one of its DNS SANs; None otherwise.
    """
    cert = peercert or {}
    dns = {value for kind, value in cert.get("subjectAltName", ()) if kind == "DNS"}
    for rdn in cert.get("subject", ()):
        for key, value in rdn:
            if key == "commonName" and value in dns:
                return str(value)
    return None


def peer_allowed(peercert: Mapping[str, Any] | None, allowed: Collection[str]) -> bool:
    """True if peer_name() is one of the allowed services."""
    return peer_name(peercert) in allowed


def allowlist_protocol(allowed: Collection[str]) -> type[asyncio.Protocol]:
    """For uvicorn.Config(http=...): drop connections whose client name is not allowed.

    uvicorn does not expose the peer certificate to the app, so the check is per connection.
    """
    from uvicorn.protocols.http.h11_impl import H11Protocol

    class AllowlistProtocol(H11Protocol):
        _rejected = False

        def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
            super().connection_made(transport)
            if not peer_allowed(transport.get_extra_info("peercert"), allowed):
                self._rejected = True
                transport.abort()

        def data_received(self, data: bytes) -> None:
            if not self._rejected:
                super().data_received(data)

    return AllowlistProtocol
