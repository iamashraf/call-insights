#!/bin/sh
# Issues dev certs into $OUT (default /w). Creates the CA there if it is missing.
# usage: issue.sh name[:SAN,SAN...] ...   e.g. kamailio:IP:192.0.2.10,DNS:localhost
# Each cert: CN and DNS SAN = name, EC P-256, serverAuth+clientAuth, 397 days.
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

if [ ! -s ca.key ]; then
  openssl req -x509 -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
    -keyout ca.key -out ca.crt -days 3650 -subj "/CN=call-insights dev CA" \
    -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
    -addext "keyUsage=critical,keyCertSign,cRLSign"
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
  openssl x509 -req -in "$name.csr" -CA ca.crt -CAkey ca.key -days 397 -sha256 \
    -extfile "$name.ext" -out "$name.crt"
  rm -f "$name.csr" "$name.ext"
  chmod 600 "$name.key"
  echo "issued $name ($san)"
done
