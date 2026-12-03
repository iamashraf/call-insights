#!/bin/sh
# Runs host-proxy/Caddyfile in a Caddy container with a throwaway CA and checks the
# client allow-list: tap-receiver passes (502, no backend), api gets 403, no cert fails.
# Runs on the Mac with podman. usage: sh tests/e2e/test_host_proxy.sh
set -u
cd "$(dirname "$0")/../.."
PODMAN=${PODMAN:-podman}
CADDY_IMG=${CADDY_IMG:?}
fail=0
t=$(mktemp -d "${TMPDIR:-/tmp}/hp.XXXXXX")
name=ci-host-proxy-test-$$
trap '$PODMAN rm -f $name >/dev/null 2>&1; rm -rf "$t"' EXIT

$PODMAN build -q -t localhost/call-insights-pki pki >/dev/null
$PODMAN build -q -t localhost/call-insights-sipp tests/e2e/sipp >/dev/null
$PODMAN run --rm --network none --user 0:0 -v "$t:/w" -v "$PWD/pki/issue.sh:/issue.sh:ro" \
  localhost/call-insights-pki sh /issue.sh host-proxy tap-receiver api >/dev/null 2>&1
mkdir -p "$t/secrets/host-proxy"
cp "$t/host-proxy.crt" "$t/secrets/host-proxy/tls.crt"
cp "$t/host-proxy.key" "$t/secrets/host-proxy/tls.key"
cp "$t/ca.crt" "$t/secrets/host-proxy/ca.crt"
chmod -R a+rX "$t"

$PODMAN run -d --name $name --network none --user 0:0 -v "$PWD/host-proxy:/hp:ro" -v "$t/secrets:/w/secrets:ro" -w /w \
  "$CADDY_IMG" caddy run --config /hp/Caddyfile --adapter caddyfile >/dev/null
sleep 2

# GET via openssl in the proxy's network namespace; prints the HTTP status line.
get() {
  cert=""
  [ "$1" = none ] || cert="-cert /c/$1.crt -key /c/$1.key"
  # shellcheck disable=SC2086
  printf 'GET %s HTTP/1.1\r\nHost: host.containers.internal\r\nConnection: close\r\n\r\n' "$2" | \
    $PODMAN run --rm -i --network container:$name --user 0:0 -v "$t:/c:ro" --entrypoint sh localhost/call-insights-sipp \
    -c "openssl s_client -quiet -connect 127.0.0.1:9443 -servername host.containers.internal -verify_return_error -CAfile /c/ca.crt $cert 2>/dev/null" \
    | head -n 1 | tr -d '\r'
}
expect() {
  got=$(get "$2" "$3")
  case "$got" in "$4"*) echo "ok   $1";; *) echo "FAIL $1 (got: ${got:-no response})"; fail=1;; esac
}
expect "tap-receiver reaches /ollama (no backend: 502)" tap-receiver /ollama/api/tags "HTTP/1.1 502"
expect "tap-receiver unknown path is 404" tap-receiver /other "HTTP/1.1 404"
expect "api cert is refused with 403" api /ollama/api/tags "HTTP/1.1 403"
if [ -z "$(get none /ollama/api/tags)" ]; then echo "ok   no client cert: no response"; else echo "FAIL no client cert got a response"; fail=1; fi
exit $fail
