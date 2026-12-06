#!/bin/sh
# Issues dev certs into $OUT (default /w). Creates the CA there if it is missing.
# usage: issue.sh name[:SAN,SAN...] ...   e.g. kamailio:IP:192.0.2.10,DNS:localhost
# Each cert: CN and DNS SAN = name, EC P-256, serverAuth+clientAuth, 180 days.
# The CA lives 825 days and may only sign the names and IPs below (critical nameConstraints).
# A name outside the list makes issue.sh fail; extend the list and rotate the CA to add one.
set -eu
umask 077
out=${OUT:-/w}
cd "$out"

for spec in "$@"; do
  name=${spec%%:*}
  printf '%s' "$name" | grep -Eqx '[a-z][a-z0-9-]{0,62}' || { echo "bad name: $name" >&2; exit 1; }
  if [ "$spec" != "$name" ]; then
    printf '%s' "${spec#*:}" | grep -Eqx '((DNS|IP):[A-Za-z0-9.:-]+)(,(DNS|IP):[A-Za-z0-9.:-]+)*' \
      || { echo "bad SAN list for $name" >&2; exit 1; }
  fi
done

# Every name issued by pki/dev-ca.sh (service names, the host proxy) plus the browser and
# loopback names. IPs: loopback and private LAN ranges, because HOST_LAN_IP is not known here.
permit=""
for d in localhost call-analytics.localhost host.containers.internal kamailio freeswitch tap-receiver \
  insights-worker api ui rec-controller scenario-runner host-proxy; do permit="$permit,permitted;DNS:$d"; done
for r in 127.0.0.0/255.0.0.0 10.0.0.0/255.0.0.0 172.16.0.0/255.240.0.0 192.168.0.0/255.255.0.0; do
  permit="$permit,permitted;IP:$r"; done

if [ ! -s ca.key ]; then
  openssl req -x509 -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
    -keyout ca.key -out ca.crt -days 825 -subj "/CN=call-insights dev CA" \
    -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -addext "nameConstraints=critical${permit}"
fi

for spec in "$@"; do
  name=${spec%%:*}
  san="DNS:$name"
  [ "$spec" = "$name" ] || san="$san,${spec#*:}"
  printf '%s\n' "basicConstraints=critical,CA:FALSE" "keyUsage=critical,digitalSignature" \
    "extendedKeyUsage=serverAuth,clientAuth" "subjectAltName=$san" > "$name.ext"
  openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
    -keyout "$name.key" -out "$name.csr" -subj "/CN=$name"
  # OpenSSL 3 picks a random serial when no -CAserial is given.
  openssl x509 -req -in "$name.csr" -CA ca.crt -CAkey ca.key -days 180 -sha256 \
    -extfile "$name.ext" -out "$name.crt"
  rm -f "$name.csr" "$name.ext"
  openssl verify -CAfile ca.crt "$name.crt" >/dev/null \
    || { rm -f "$name.crt" "$name.key"; echo "$name ($san) is outside the CA name constraints" >&2; exit 1; }
  chmod 600 "$name.key"
  echo "issued $name ($san)"
done
