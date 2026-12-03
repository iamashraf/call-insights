"""Fake whisper-server and Ollama behind mTLS, for `make e2e-fake`. Stdlib only.

Stands in for the host proxy (it presents the host-proxy cert, reached as host-proxy:9000 on the
internal network), so no request reaches the Mac. Every request is logged as one JSON line.
Whisper segments are shorter than 1 s, so the worker never needs the tone model.
"""

import json
import ssl
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SECRETS = "/run/secrets"
PORT = 9000


def instance(schema: dict, defs: dict) -> object:
    """A minimal value that validates against a pydantic JSON schema."""
    if "$ref" in schema:
        return instance(defs[schema["$ref"].rsplit("/", 1)[-1]], defs)
    if "enum" in schema:
        return schema["enum"][0]
    if "const" in schema:
        return schema["const"]
    if "anyOf" in schema:
        return instance(schema["anyOf"][0], defs)
    kind = schema.get("type")
    if kind == "object":
        props = schema.get("properties", {})
        return {k: instance(props[k], defs) for k in schema.get("required", props)}
    if kind == "array":
        return []
    if kind in ("number", "integer"):
        return 0
    if kind == "boolean":
        return False
    return "fake " + "x" * max(schema.get("minLength", 0) - 5, 0)


class Handler(BaseHTTPRequestHandler):
    def _reply(self, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        cert = self.connection.getpeercert() or {}
        client = next((v for rdn in cert.get("subject", ()) for k, v in rdn if k == "commonName"), None)
        line = {"method": "POST", "path": self.path, "client": client, "bytes": len(raw)}
        print(json.dumps(line), flush=True)
        if self.path == "/whisper/inference":
            self._reply({"segments": [{"start": 0.0, "end": 0.5, "text": "fake words"}]})
        elif self.path == "/ollama/api/chat":
            schema = json.loads(raw)["format"]
            content = json.dumps(instance(schema, schema.get("$defs", {})))
            self._reply({"message": {"role": "assistant", "content": content}})
        else:
            self.send_error(404)

    def log_message(self, *args: object) -> None:
        pass  # one JSON line per request instead


def main() -> None:
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=f"{SECRETS}/ca.crt")
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(f"{SECRETS}/tls.crt", f"{SECRETS}/tls.key")
    ctx.verify_mode = ssl.CERT_REQUIRED
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)  # noqa: S104 - internal network only
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    print(f"fake models listening on {PORT}", file=sys.stderr, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
