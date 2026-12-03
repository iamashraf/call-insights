"""Behaviour checks for the two TLS proxies (stdlib only, runs in the uv image).

  host     host proxy at 127.0.0.1:9443; starts the stub Ollama/whisper on 11434/8178 itself
  stub-api TLS stub for the api on :8000 (certs from /c), for the ui test
  ui       ui proxy at https://ui:8443, with stub-api reachable as api:8000
Certs come from the test's throwaway CA in /c. Prints ok/FAIL lines; exit 1 on any FAIL.
"""

import base64
import hashlib
import http.client
import http.server
import json
import socket
import ssl
import sys
import threading
import time
import warnings

MARKER = "proxy-log-marker-7f3a"  # the shell test greps the proxy's logs for it
# Error log lines name the request line and client address by design; the marker goes
# where secrets and client data travel: cookies, other headers and bodies.
SECRET = {"Cookie": f"s={MARKER}", "X-Note": MARKER}
SLOW = 65  # past nginx's 60s default proxy_read_timeout
failed = False


def check(name: str, cond: bool, got: object = "") -> None:
    global failed
    print(f"ok   {name}" if cond else f"FAIL {name} (got: {got})", flush=True)
    failed |= not cond


# --- stub upstream -------------------------------------------------------------------------


class Stub(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list[str] = []

    def log_message(self, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        self.handle_any()

    def do_POST(self) -> None:
        self.handle_any()

    def handle_any(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        Stub.seen.append(self.path)
        if self.path.endswith("/boom"):
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        if self.headers.get("upgrade", "").lower() == "websocket":
            key = self.headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
            accept = base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", accept)
            self.end_headers()
            self.wfile.flush()
            time.sleep(SLOW)
            self.wfile.write(b"\x81\x04late")  # one unmasked text frame
            self.wfile.flush()
            time.sleep(2)
            self.close_connection = True
            return
        if self.path.endswith("/slow"):
            time.sleep(SLOW)
        if self.path.endswith("/stream"):
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for i, part in enumerate((b"one", b"two")):
                if i:
                    time.sleep(2)
                self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            return
        echo = {
            "path": self.path,
            "len": len(body),
            "xff": self.headers.get_all("x-forwarded-for"),
            "xfp": self.headers.get("x-forwarded-proto"),
            "origin": self.headers.get("origin"),
        }
        out = json.dumps(echo).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def serve(port: int, tls: ssl.SSLContext | None = None, host: str = "127.0.0.1") -> None:
    srv = http.server.ThreadingHTTPServer((host, port), Stub)
    if tls:
        srv.socket = tls.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


# --- client --------------------------------------------------------------------------------


def ctx(cert: str | None, *, version: ssl.TLSVersion | None = None, ciphers: str | None = None) -> ssl.SSLContext:
    c = ssl.create_default_context(cafile="/c/ca.crt")
    c.check_hostname = False  # the CA is what is being tested, not the name
    if version:
        with warnings.catch_warnings(action="ignore", category=DeprecationWarning):  # TLS 1.1 on purpose
            c.minimum_version = c.maximum_version = version
    if ciphers:
        c.set_ciphers(ciphers)
    if cert:
        c.load_cert_chain(f"/c/{cert}.crt", f"/c/{cert}.key")
    return c


def connect(addr, c: ssl.SSLContext, timeout) -> http.client.HTTPSConnection:
    """addr is (ip, port, name): the name is the SNI and Host, as the real clients send."""
    ip, port, name = addr
    conn = http.client.HTTPSConnection(name, port, context=c, timeout=timeout)
    conn.sock = c.wrap_socket(socket.create_connection((ip, port), timeout), server_hostname=name)
    return conn


def request(addr, cert, method, path, body=None, headers=None, timeout=10, **tls):
    """(status, headers, body) or (None, None, error) when there is no HTTP response."""
    c, conn = ctx(cert, **tls), None  # a missing cert file must fail the run, not look refused
    try:
        conn = connect(addr, c, timeout)
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        return r.status, r.headers, r.read()
    except (OSError, http.client.HTTPException) as e:
        return None, None, repr(e)
    finally:
        if conn:
            conn.close()


def tls_checks(addr, cert) -> None:
    port = addr[1]
    s, _, b = request(addr, cert, "GET", "/", headers=SECRET, version=ssl.TLSVersion.TLSv1_1, ciphers="DEFAULT:@SECLEVEL=0")
    check(f"{port}: TLS 1.1 refused", s is None, s)
    for v in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
        s, _, b = request(addr, cert, "GET", "/", headers=SECRET, version=v)
        check(f"{port}: {v.name} accepted", s is not None, b)
    s, _, b = request(addr, cert, "GET", "/", headers=SECRET, version=ssl.TLSVersion.TLSv1_2, ciphers="ECDHE-ECDSA-AES128-SHA")
    check(f"{port}: TLS 1.2 CBC cipher refused", s is None, s)


def streams(addr, cert, path) -> None:
    conn = connect(addr, ctx(cert), 15)
    t0 = time.monotonic()
    conn.request("GET", path)
    r = conn.getresponse()
    first = r.read(3)
    t1 = time.monotonic() - t0
    rest = r.read()
    t2 = time.monotonic() - t0
    conn.close()
    check(f"{path} streams (first chunk before the 2s pause)", first == b"one" and t1 < 1.5 <= t2, (first, rest, t1, t2))


def run_parallel(*fns) -> None:
    def guarded(f) -> None:
        try:
            f()
        except Exception as e:  # a crash in a thread must still fail the run
            check(f"{f.__name__} ran to the end", False, repr(e))

    threads = [threading.Thread(target=guarded, args=(f,)) for f in fns]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


# --- host proxy ----------------------------------------------------------------------------


def host() -> None:
    serve(11434)
    serve(8178)
    hp = ("127.0.0.1", 9443, "host.containers.internal")

    def slow() -> None:
        s, _, b = request(hp, "insights-worker", "POST", "/ollama/api/chat/slow", b"{}", timeout=SLOW + 30)
        check(f"a {SLOW}s upstream reply is not cut off", s == 200, (s, b))

    def fast() -> None:
        s, _, b = request(hp, "tap-receiver", "GET", "/ollama/api/tags?q=1", headers={"X-Forwarded-For": "6.6.6.6", **SECRET})
        e = json.loads(b) if s == 200 else {}
        check("tap-receiver reaches ollama with /ollama stripped", e.get("path") == "/api/tags?q=1", (s, b))
        check("client X-Forwarded-For is replaced", e.get("xff") == ["127.0.0.1"], e.get("xff"))
        audio = b"\0" * (5 << 20)
        s, _, b = request(hp, "insights-worker", "POST", "/whisper/inference", audio + MARKER.encode(), SECRET)
        e = json.loads(b) if s == 200 else {}
        check("insights-worker posts 5 MB to whisper with /whisper stripped", (e.get("path"), e.get("len")) == ("/inference", len(audio) + len(MARKER)), (s, b[:200]))
        for path in ("/other", "/ollama", "/whisper", "/whisperx/a", "/"):
            s, _, b = request(hp, "tap-receiver", "GET", path)
            check(f"allowed client, {path}: 404", s == 404, s)
        for cert in ("api", "nm-upper", "nm-suffix", "nm-prefix", "nm-extra-rdn"):
            s, _, b = request(hp, cert, "GET", "/ollama/refused", MARKER.encode(), SECRET)
            check(f"client cert {cert}: 403", s == 403, s)
        for cert in (None, "foreign"):
            s, _, b = request(hp, cert, "GET", "/ollama/refused", MARKER.encode(), SECRET)
            check(f"client cert {cert or 'none'}: no HTTP response", s is None, s)
        leaked = [p for p in Stub.seen if "refused" in p]
        check("refused clients never reach an upstream", not leaked, leaked)
        streams(hp, "tap-receiver", "/ollama/stream")
        tls_checks(hp, "tap-receiver")

    run_parallel(slow, fast)


# --- ui ------------------------------------------------------------------------------------

HEADERS = ("strict-transport-security", "x-content-type-options", "x-frame-options", "referrer-policy")


def no_version(h) -> bool:
    return not any(c.isdigit() for c in h.get("server") or "")


def stub_api() -> None:
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(f"/c/{sys.argv[2]}.crt", f"/c/{sys.argv[2]}.key")
    serve(8000, tls, "0.0.0.0")
    threading.Event().wait()


def ui() -> None:
    up = ("ui", 8443, "ui")

    def live() -> None:
        raw = socket.create_connection(up[:2], timeout=SLOW + 30)
        sock = ctx(None).wrap_socket(raw)
        sock.sendall(
            b"GET /api/live HTTP/1.1\r\nHost: ui:8443\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Origin: https://ui:8443\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"
        )
        data = b""
        while b"\r\n\r\n" not in data:
            data += sock.recv(4096)
        head, _, frame = data.partition(b"\r\n\r\n")
        check("/api/live upgrades to a websocket", head.startswith(b"HTTP/1.1 101"), head[:40])
        while len(frame) < 6:
            chunk = sock.recv(4096)
            if not chunk:
                break
            frame += chunk
        check(f"websocket survives {SLOW}s idle", frame[:6] == b"\x81\x04late", frame)
        sock.close()

    def rest() -> None:
        for path in ("/", "/calls/abc"):
            s, h, b = request(up, None, "GET", path)
            check(f"{path} serves index.html", s == 200 and b"ui-test-index" in b, (s, b[:80]))
            if s == 200:
                check(f"{path} has the security headers", all(h.get(x) for x in HEADERS), dict(h))
                check(f"{path} CSP is the app policy", "script-src 'self'" in (h.get("content-security-policy") or ""), h.get("content-security-policy"))
                check(f"{path} Server header has no version", no_version(h), h.get("server"))
        s, h, b = request(up, None, "POST", "/api/x?limit=5", MARKER.encode(), {"X-Forwarded-For": "6.6.6.6", "Origin": "https://ui:8443", **SECRET})
        e = json.loads(b) if s == 200 else {}
        check("/api/ is proxied with the path kept", e.get("path") == "/api/x?limit=5", (s, b[:200]))
        xff = e.get("xff") or ["?"]
        check("client X-Forwarded-For is replaced by the client address", len(xff) == 1 and "6.6.6.6" not in xff[0], xff)
        check("X-Forwarded-Proto https and Origin passed", (e.get("xfp"), e.get("origin")) == ("https", "https://ui:8443"), e)
        if s == 200:
            check("api responses get no ui CSP", h.get("content-security-policy") is None, h.get("content-security-policy"))
            check("upstream Server header is not passed", "Python" not in (h.get("server") or ""), h.get("server"))
        streams(up, None, "/api/calls/x/stream")
        s, h, b = request(up, None, "POST", "/api/boom", MARKER.encode(), SECRET)
        check("api failure: 502", s == 502, s)
        if s == 502:
            check("502 has the security headers", all(h.get(x) for x in HEADERS), dict(h))
            check("502 has the error CSP and no-store", "default-src 'none'" in (h.get("content-security-policy") or "") and h.get("cache-control") == "no-store", dict(h))
            check("502 Server header has no version", no_version(h), h.get("server"))
        tls_checks(up, None)

    run_parallel(live, rest)


def ui_wrong_ca() -> None:
    s, h, b = request(("ui", 8443, "ui"), None, "GET", "/api/x")
    check("api cert rejected: 502", s == 502, (s, b[:80]))


def ui_recreated() -> None:
    s, h, b = request(("ui", 8443, "ui"), None, "GET", "/api/x")
    check("api recreated (new IP): proxied again", s == 200, (s, b[:80]))


if __name__ == "__main__":
    {"host": host, "stub-api": stub_api, "ui": ui, "ui-wrong-ca": ui_wrong_ca, "ui-recreated": ui_recreated}[sys.argv[1]]()
    sys.exit(1 if failed else 0)
