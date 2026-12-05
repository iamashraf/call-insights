"""python -m scenario_runner render|run <id> | serve."""

import argparse
import asyncio
import ssl

import uvicorn
from insights import logging, tls

from scenario_runner import runner
from scenario_runner.app import app


def main() -> None:
    parser = argparse.ArgumentParser(prog="scenario_runner")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("render", "run"):
        sub.add_parser(name).add_argument("id")
    sub.add_parser("serve")
    args = parser.parse_args()
    logging.setup("scenario-runner")
    if args.command == "render":
        runner.render_scenario(args.id)
    elif args.command == "run":
        print(asyncio.run(runner.run_scenario(args.id)))
    else:
        runner.render_all()  # before listening: a request during a render would place a late call
        uvicorn.run(
            app,
            host="0.0.0.0",  # noqa: S104 - container network only, mTLS enforced
            port=8300,
            ssl_certfile=tls.CERT,
            ssl_keyfile=tls.KEY,
            ssl_ca_certs=str(tls.CA),
            ssl_cert_reqs=ssl.CERT_REQUIRED,
            http=tls.allowlist_protocol({"api"}),
            ws="none",
            log_config=None,
        )


if __name__ == "__main__":
    main()
