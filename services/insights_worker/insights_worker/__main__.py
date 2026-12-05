"""python -m insights_worker: HTTPS on 8100, rec-controller's client certificate only."""

import os
import ssl
from pathlib import Path

import uvicorn
from insights import logging, tls
from insights.storage import LocalStorage

from insights_worker.app import Worker, api_url, create_app


def main() -> None:
    logging.setup("insights-worker")
    api_url()  # fail at start, not after a call's analysis
    worker = Worker(LocalStorage(Path(os.environ.get("DATA_DIR", "/data/calls"))))
    uvicorn.run(
        create_app(worker),
        host="0.0.0.0",  # noqa: S104 - container network only, mTLS enforced
        port=8100,
        ssl_certfile=tls.CERT,
        ssl_keyfile=tls.KEY,
        ssl_ca_certs=str(tls.CA),
        ssl_cert_reqs=ssl.CERT_REQUIRED,
        http=tls.allowlist_protocol({"rec-controller"}),
        ws="none",
        log_config=None,
    )


if __name__ == "__main__":
    main()
