"""uvicorn config for the internal port: CA-verified client certs plus a name allow list.

The verified name is put in scope["client_name"]; the routes decide what each name may do.
"""

import asyncio
import logging
import ssl
from pathlib import Path
from typing import Any

from starlette.types import Receive, Scope, Send
from uvicorn import Config
from uvicorn.protocols.http.h11_impl import H11Protocol

log = logging.getLogger("api")

ALLOWED_CLIENTS = frozenset({"rec-controller", "tap-receiver", "insights-worker"})


def peer_name(peercert: dict[str, Any] | None) -> str | None:
    """The service name: the certificate's CN, which must also be one of its DNS SANs."""
    cert = peercert or {}
    dns = {value for kind, value in cert.get("subjectAltName", ()) if kind == "DNS"}
    for rdn in cert.get("subject", ()):
        for key, value in rdn:
            if key == "commonName" and value in dns:
                return str(value)
    return None


class AllowListProtocol(H11Protocol):
    # uvicorn does not pass the peer certificate to the app, so the check lives on the connection.
    rejected = False

    def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
        super().connection_made(transport)
        name = peer_name(transport.get_extra_info("peercert"))
        if name not in ALLOWED_CLIENTS:
            log.warning("refused internal client %r", name)
            self.rejected = True
            transport.abort()
            return
        app = self.app

        async def with_name(scope: Scope, receive: Receive, send: Send) -> None:
            scope["client_name"] = name
            await app(scope, receive, send)

        self.app = with_name  # this connection only

    def data_received(self, data: bytes) -> None:
        if not self.rejected:
            super().data_received(data)


def internal_config(app: Any, *, certfile: Path, keyfile: Path, cafile: Path, host: str, port: int) -> Config:
    return Config(
        app,
        host=host,
        port=port,
        http=AllowListProtocol,
        ws="none",
        ssl_certfile=str(certfile),
        ssl_keyfile=str(keyfile),
        ssl_ca_certs=str(cafile),
        ssl_cert_reqs=ssl.CERT_REQUIRED,
        proxy_headers=False,
        server_header=False,
        log_config=None,
    )
