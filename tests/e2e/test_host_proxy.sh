#!/bin/sh
# Runs host-proxy/nginx.conf in an nginx container (same hardening as the stack) with a
# throwaway CA and checks it with tests/e2e/proxy_check.py, which stubs Ollama and whisper.
# Runs on the Mac with podman. usage: sh tests/e2e/test_host_proxy.sh
set -u
cd "$(dirname "$0")/../.."
PODMAN=${PODMAN:-podman}
PROXY=${PROXY:-nginx}
PROXY_IMG=${PROXY_IMG:?}
UV_IMG=${UV_IMG:?}
fail=0
t=$(mktemp -d "${TMPDIR:-/tmp}/hp.XXXXXX")
name=ci-host-proxy-test-$$
trap '$PODMAN rm -f -t 2 $name >/dev/null 2>&1; rm -rf "$t"' EXIT

$PODMAN build -q -t localhost/call-insights-pki pki >/dev/null
$PODMAN run --rm --network none --user 0:0 -v "$t:/w" -v "$PWD/pki/issue.sh:/issue.sh:ro" \
  -v "$PWD/tests/e2e/near_miss_certs.sh:/nm.sh:ro" localhost/call-insights-pki \
  sh -c 'sh /issue.sh host-proxy tap-receiver insights-worker api && sh /nm.sh' >/dev/null 2>&1
mkdir -p "$t/secrets/host-proxy"
cp "$t/host-proxy.crt" "$t/secrets/host-proxy/tls.crt"
cp "$t/host-proxy.key" "$t/secrets/host-proxy/tls.key"
cp "$t/ca.crt" "$t/secrets/host-proxy/ca.crt"
chmod -R a+rX "$t"

case $PROXY in
  nginx) $PODMAN run -d --name $name --network none --user 10005:10005 --read-only --tmpfs /tmp \
    --cap-drop ALL --security-opt no-new-privileges -v "$PWD/host-proxy:/w/host-proxy:ro" -v "$t/secrets:/w/secrets:ro" \
    --entrypoint nginx "$PROXY_IMG" -p /tmp/ -c /w/host-proxy/nginx.conf -e stderr -g 'daemon off;' >/dev/null;;
  caddy) $PODMAN run -d --name $name --network none --user 0:0 -v "$PWD/host-proxy:/hp:ro" -v "$t/secrets:/w/secrets:ro" -w /w \
    "$PROXY_IMG" caddy run --config /hp/Caddyfile --adapter caddyfile >/dev/null;;
esac
sleep 2

$PODMAN run --rm --network container:$name --user 0:0 -v "$t:/c:ro" -v "$PWD/tests/e2e/proxy_check.py:/proxy_check.py:ro" \
  "$UV_IMG" python3 -I /proxy_check.py host || fail=1
if $PODMAN logs $name 2>&1 | grep -q proxy-log-marker; then echo "FAIL request data in proxy logs"; fail=1; else echo "ok   no request data in proxy logs"; fi
exit $fail
