#!/bin/sh
# Runs the ui proxy (ui/nginx.conf in the nginx image, started by nginx/start.sh) on a
# throwaway internal network with a stub api, then checks it with tests/e2e/proxy_check.py.
# Runs on the Mac with podman. usage: sh tests/e2e/test_ui_proxy.sh
set -u
cd "$(dirname "$0")/../.."
PODMAN=${PODMAN:-podman}
PROXY=${PROXY:-nginx}
PROXY_IMG=${PROXY_IMG:?}
UV_IMG=${UV_IMG:?}
fail=0
t=$(mktemp -d "${TMPDIR:-/tmp}/ui.XXXXXX")
net=ci-ui-test-$$
ui=ci-ui-test-ui-$$
api=ci-ui-test-api-$$
trap '$PODMAN rm -f -t 2 $ui $api >/dev/null 2>&1; $PODMAN network rm -f $net >/dev/null 2>&1; rm -rf "$t"' EXIT

$PODMAN build -q -t localhost/call-insights-pki pki >/dev/null
$PODMAN run --rm --network none --user 0:0 -v "$t:/w" -v "$PWD/pki/issue.sh:/issue.sh:ro" localhost/call-insights-pki \
  sh -c 'sh /issue.sh ui api && mkdir other && OUT=/w/other sh /issue.sh api && mv other/api.crt foreign-api.crt && mv other/api.key foreign-api.key && rm -rf other' >/dev/null 2>&1
mkdir -p "$t/run" "$t/srv"
cp "$t/ca.crt" "$t/run/ca.crt"; cp "$t/ui.crt" "$t/run/tls.crt"; cp "$t/ui.key" "$t/run/tls.key"
echo '<!doctype html><title>ui-test-index</title>' > "$t/srv/index.html"
chmod -R a+rX "$t"

$PODMAN network create --internal $net >/dev/null
stub() { # cert name
  $PODMAN run -d --name $api --network $net --network-alias api --user 0:0 -v "$t:/c:ro" \
    -v "$PWD/tests/e2e/proxy_check.py:/proxy_check.py:ro" "$UV_IMG" python3 -I /proxy_check.py stub-api "$1" >/dev/null
}
stub api
case $PROXY in
  nginx) $PODMAN run -d --name $ui --network $net --network-alias ui --user 10005:10005 --read-only --tmpfs /tmp \
    --cap-drop ALL --security-opt no-new-privileges -v "$t/run:/run/secrets:ro" -v "$t/srv:/srv:ro" \
    -v "$PWD/ui/nginx.conf:/etc/nginx/nginx.conf:ro" -v "$PWD/nginx/start.sh:/start.sh:ro" \
    --entrypoint sh "$PROXY_IMG" /start.sh >/dev/null;;
  caddy) $PODMAN run -d --name $ui --network $net --network-alias ui --user 0:0 -e XDG_DATA_HOME=/tmp/c -e XDG_CONFIG_HOME=/tmp/c \
    -v "$t/run:/run/secrets:ro" -v "$t/srv:/srv:ro" -v "$PWD/ui/Caddyfile:/etc/caddy/Caddyfile:ro" \
    "$PROXY_IMG" caddy run --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null;;
esac
sleep 2

check() {
  $PODMAN run --rm --network $net --user 0:0 -v "$t:/c:ro" -v "$PWD/tests/e2e/proxy_check.py:/proxy_check.py:ro" \
    "$UV_IMG" python3 -I /proxy_check.py "$1" || fail=1
}
check ui
$PODMAN rm -f -t 2 $api >/dev/null; stub foreign-api; sleep 2
check ui-wrong-ca
$PODMAN rm -f -t 2 $api >/dev/null; stub api; sleep 12
check ui-recreated
if $PODMAN logs $ui 2>&1 | grep -q proxy-log-marker; then echo "FAIL request data in proxy logs"; fail=1; else echo "ok   no request data in proxy logs"; fi
exit $fail
