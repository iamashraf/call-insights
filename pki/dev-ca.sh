#!/bin/sh
# Dev PKI: a local CA plus one cert per service, stored as podman secrets
# (call_insights_ca_crt, call_insights_tls_{crt,key}_<service>). Keys never enter the repo.
# The CA key and the host-proxy files (nginx runs on the Mac) stay in the
# gitignored secrets/ folder with mode 600.
# usage: pki/dev-ca.sh            issue certs that are missing
#        pki/dev-ca.sh --rotate   reissue every service cert (the CA stays)
# PKI_NEW_CA=1 allows replacing the shared CA when secrets/pki/ca.key is missing, and
#   (with --rotate) replacing a CA that has no name constraints or expires within 30 days.
# CA: name-constrained, 825 days. Service certs: 180 days. When the CA nears its end, run
#   make pki-rotate PKI_NEW_CA=1 (new CA, every cert reissued), then restart services and
#   re-trust ca.crt. Plain make pki warns about an old CA but does not touch it.
set -eu
cd "$(dirname "$0")/.."
PODMAN=${PODMAN:-podman}
IMG=localhost/call-insights-pki
: "${HOST_LAN_IP:?set HOST_LAN_IP in .env}"
lan="IP:$HOST_LAN_IP,IP:127.0.0.1,DNS:localhost"
web="IP:127.0.0.1,DNS:localhost,DNS:call-analytics.localhost"
SERVICES="kamailio:$lan freeswitch tap-receiver insights-worker api ui:$web rec-controller scenario-runner host-proxy:DNS:host.containers.internal"

# The podman secrets are shared by every checkout on the machine, ca.key is not.
if [ ! -s secrets/pki/ca.key ] && [ "${PKI_NEW_CA:-}" != 1 ]; then
  names=$($PODMAN secret ls --format '{{.Name}}') # a podman error stops here, not read as "no CA"
  if printf '%s\n' "$names" | grep -qx call_insights_ca_crt; then
    cat >&2 <<MSG
pki: stopped, nothing changed.
podman already has the call_insights_ca_crt secret, but $PWD/secrets/pki/ca.key is missing.
Another checkout probably created that CA. A new one would replace it and break that checkout.
 - To reuse it, copy that checkout's whole secrets directory here:
     cp -Rp /path/to/other/checkout/secrets/. $PWD/secrets
 - To replace the CA for every checkout on purpose:
     make pki PKI_NEW_CA=1
MSG
    exit 1
  fi
fi

rotate=0
[ "${1:-}" = --rotate ] && rotate=1

# Old CAs have no name constraints and last 10 years. Never replace one without consent.
newca=0
if [ -s secrets/pki/ca.key ] && [ -s secrets/pki/ca.crt ]; then
  weak=""
  openssl x509 -in secrets/pki/ca.crt -noout -text | grep -q 'Name Constraints' || weak="has no name constraints (it can sign a cert for any site)"
  openssl x509 -in secrets/pki/ca.crt -noout -checkend 2592000 >/dev/null || weak="${weak:+$weak and }expires within 30 days"
  if [ -n "$weak" ]; then
    if [ "${PKI_NEW_CA:-}" = 1 ] && [ $rotate = 1 ]; then newca=1
    elif [ $rotate = 1 ] || ! openssl x509 -in secrets/pki/ca.crt -noout -checkend 0 >/dev/null; then
      cat >&2 <<MSG
pki: stopped, nothing changed.
secrets/pki/ca.crt $weak.
Replace it on purpose: make pki-rotate PKI_NEW_CA=1
That makes a new CA and reissues every cert. Then restart services and trust the new ca.crt.
MSG
      exit 1
    else
      echo "pki: warning: secrets/pki/ca.crt $weak. Run: make pki-rotate PKI_NEW_CA=1" >&2
    fi
  fi
fi
# A new CA invalidates every cert signed by the old one.
[ -s secrets/pki/ca.key ] && [ $newca = 0 ] || rotate=1

has_secret() { $PODMAN secret inspect "$1" >/dev/null 2>&1; }

todo=""
for spec in $SERVICES; do
  name=${spec%%:*}
  if [ $rotate = 1 ] || ! has_secret "call_insights_tls_key_$name"; then todo="$todo $spec"; fi
done
if [ -z "$todo" ]; then echo "pki: all certs present (use --rotate to reissue)"; exit 0; fi

umask 077
mkdir -p secrets/pki secrets/host-proxy
work=$(mktemp -d secrets/tmp.XXXXXX)
trap 'rm -rf "$work"' EXIT
[ $newca = 1 ] || cp secrets/pki/ca.key secrets/pki/ca.crt "$work/" 2>/dev/null || true

$PODMAN build -q -t $IMG -f pki/Containerfile pki >/dev/null
# shellcheck disable=SC2086
$PODMAN run --rm --network none --cap-drop ALL --user 0:0 \
  -v "$PWD/$work:/w" -v "$PWD/pki/issue.sh:/issue.sh:ro" $IMG sh /issue.sh $todo

cp "$work/ca.key" "$work/ca.crt" secrets/pki/
$PODMAN secret create --replace call_insights_ca_crt "$work/ca.crt" >/dev/null
for spec in $todo; do
  name=${spec%%:*}
  $PODMAN secret create --replace "call_insights_tls_crt_$name" "$work/$name.crt" >/dev/null
  $PODMAN secret create --replace "call_insights_tls_key_$name" "$work/$name.key" >/dev/null
  if [ "$name" = host-proxy ]; then
    cp "$work/host-proxy.crt" secrets/host-proxy/tls.crt
    cp "$work/host-proxy.key" secrets/host-proxy/tls.key
    cp "$work/ca.crt" secrets/host-proxy/ca.crt
  fi
done
cat <<MSG
pki: done. Restart services after a rotation.
secrets/pki/ca.crt can sign only these names: localhost, call-analytics.localhost,
host.containers.internal, the service names (kamailio, freeswitch, tap-receiver,
insights-worker, api, ui, rec-controller, scenario-runner, host-proxy), and IPs in
127/8, 10/8, 172.16/12, 192.168/16. It cannot sign any other site. It lasts 825 days
and the certs 180 days; rotate before then with: make pki-rotate PKI_NEW_CA=1
Trust it only on softphones and in a separate browser profile you use for this project.
Keep secrets/pki/ca.key private: anyone holding it can sign certs for those names.
MSG
