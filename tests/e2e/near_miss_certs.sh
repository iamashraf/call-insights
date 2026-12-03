#!/bin/sh
# Certs that must NOT pass the host proxy's CN allow-list: near misses signed by the same
# CA (nm-*), and a tap-receiver cert from another CA (foreign). Runs in the pki image after
# issue.sh, in its output folder (default /w).
set -eu
umask 077
cd "${OUT:-/w}"
printf '%s\n' "basicConstraints=critical,CA:FALSE" "keyUsage=critical,digitalSignature" \
  "extendedKeyUsage=clientAuth" > nm.ext
issue() { # name subject
  openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout "$1.key" -out "$1.csr" -subj "$2"
  openssl x509 -req -in "$1.csr" -CA ca.crt -CAkey ca.key -days 1 -sha256 -extfile nm.ext -out "$1.crt"
  rm -f "$1.csr"
}
issue nm-upper /CN=TAP-RECEIVER
issue nm-suffix /CN=tap-receiver-x
issue nm-prefix /CN=x-tap-receiver
issue nm-extra-rdn /O=x/CN=tap-receiver
mkdir -p other && OUT="$PWD/other" sh /issue.sh tap-receiver
cp other/tap-receiver.crt foreign.crt && cp other/tap-receiver.key foreign.key
rm -rf other nm.ext
