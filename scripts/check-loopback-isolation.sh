#!/bin/sh
# Live check for the loopback isolation (docs/CONTRACTS.md, Networks). Needs the running stack
# (make up) and the host proxy (make host-proxy). Opens a decoy listener on a random 127.0.0.1
# port on this Mac, then checks that freeswitch, tap-receiver and insights-worker cannot reach it
# or the podman host side, and that the two workers still reach the host proxy through host-relay.
set -u
PODMAN=${PODMAN:-podman}
P=${PROJECT:-call-insights}
fail=0
ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; fail=1; }

d=$(mktemp -d)
python3 - "$d" <<'EOF' &
import socket, sys
s = socket.socket()
s.bind(("127.0.0.1", 0))
s.listen(16)
open(f"{sys.argv[1]}/port", "w").write(str(s.getsockname()[1]))
while True:
    c, _ = s.accept()
    open(f"{sys.argv[1]}/hits", "a").write("hit\n")
    c.close()
EOF
decoy=$!
trap 'kill $decoy 2>/dev/null; rm -rf "$d"' EXIT INT TERM
i=0
while [ ! -s "$d/port" ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i + 1)); done
port=$(cat "$d/port" 2>/dev/null) || { echo "FAIL decoy listener did not start"; exit 1; }
echo "decoy listening on 127.0.0.1:$port"
hits() { [ -f "$d/hits" ] && wc -l < "$d/hits" | tr -d ' ' || echo 0; }

# Without a control that reaches the decoy, a blocked probe proves nothing.
if $PODMAN run --rm --network "${P}_hostlink" --cap-drop ALL --security-opt no-new-privileges \
     --entrypoint bash localhost/call-insights-freeswitch-egress \
     -c "timeout 5 bash -c 'exec 3<>/dev/tcp/host.containers.internal/$port'" 2>/dev/null \
   && sleep 1 && [ "$(hits)" = 1 ]; then
  ok "control: an unfiltered container on hostlink reaches the decoy"
else
  echo "FAIL control: the decoy is not reachable from an unfiltered container; result inconclusive"
  exit 2
fi

targets="host.containers.internal:$port 192.168.127.254:$port 169.254.1.2:$port 192.168.127.1:80"

# freeswitch has bash and no python.
fs_probe='gw=$(getent ahostsv4 host.containers.internal | awk "NR==1{print \$1}")
rc=0
for t in '"$targets"' ${gw:+$gw:'"$port"'}; do
  if timeout 5 bash -c "exec 3<>/dev/tcp/${t%:*}/${t##*:}" 2>/dev/null; then echo "  reached $t"; rc=1
  else echo "  blocked $t"; fi
done
exit $rc'
echo "freeswitch: trying $targets and the resolved gateway"
if $PODMAN exec "${P}_freeswitch_1" bash -c "$fs_probe"; then ok "freeswitch reaches nothing on the host side"
else bad "freeswitch reached the host side"; fi

$PODMAN exec "${P}_freeswitch_1" bash -c 'getent hosts kamailio >/dev/null && timeout 5 bash -c "exec 3<>/dev/tcp/tap-receiver/9300"' \
  && ok "freeswitch still resolves kamailio and reaches tap-receiver:9300" \
  || bad "freeswitch lost the internal network"
$PODMAN exec "${P}_freeswitch_1" bash -c 'timeout 5 bash -c "exec 3<>/dev/tcp/host-proxy/9443"' 2>/dev/null \
  && bad "freeswitch reaches host-relay (host-proxy:9443)" || ok "freeswitch cannot reach host-relay"

py_probe='
import socket, sys
port = sys.argv[1]
targets = sys.argv[2].split()
try:
    targets.append(socket.gethostbyname("host.containers.internal") + ":" + port)
except OSError:
    print("  host.containers.internal does not resolve")
rc = 0
for t in targets:
    host, p = t.rsplit(":", 1)
    try:
        socket.create_connection((host, int(p)), timeout=5).close()
        print("  reached", t); rc = 1
    except OSError as e:
        print("  blocked", t, type(e).__name__)
sys.exit(rc)
'
relay_probe='
import http.client, ssl
ctx = ssl.create_default_context(cafile="/run/secrets/ca.crt")
ctx.load_cert_chain("/run/secrets/tls.crt", "/run/secrets/tls.key")
c = http.client.HTTPSConnection("host-proxy", 9443, context=ctx, timeout=10)
c.request("GET", "/ollama/api/tags")
print(c.getresponse().status)
'
for svc in tap-receiver insights-worker; do
  echo "$svc: trying $targets and the resolved gateway"
  if $PODMAN exec "${P}_${svc}_1" python -c "$py_probe" "$port" "$targets"; then ok "$svc reaches nothing on the host side"
  else bad "$svc reached the host side"; fi
  # 404: TLS to the host-proxy cert and the client cert both passed; GET on /api/tags is not allowed.
  # 403 would mean the host proxy did not accept the client certificate.
  st=$($PODMAN exec "${P}_${svc}_1" python -c "$relay_probe" 2>&1 | tail -n 1)
  [ "$st" = 404 ] && ok "$svc reaches the host proxy through host-relay (mTLS, HTTP 404 as expected)" \
    || bad "$svc through host-relay: expected HTTP 404 from the host proxy, got: $st"
done

$PODMAN exec "${P}_host-relay_1" sh -c true 2>/dev/null && bad "host-relay has a shell" || ok "host-relay has no shell"

[ "$(hits)" = 1 ] && ok "decoy saw only the control connection" || bad "decoy saw $(hits) connections, expected 1"
exit $fail
