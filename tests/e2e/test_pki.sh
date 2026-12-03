#!/bin/sh
# Checks pki/issue.sh. Runs inside the pki tool image: sh tests/e2e/test_pki.sh
set -u
fail=0
ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; fail=1; }
check() { if eval "$2" >/dev/null 2>&1; then ok "$1"; else bad "$1"; fi; }

here=$(cd "$(dirname "$0")/../.." && pwd)
OUT=$(mktemp -d); export OUT
sh "$here/pki/issue.sh" kamailio:IP:192.0.2.10,DNS:localhost api >/dev/null 2>&1

check "ca created" "[ -s $OUT/ca.crt ] && [ -s $OUT/ca.key ]"
check "ca is a CA" "openssl x509 -in $OUT/ca.crt -noout -ext basicConstraints | grep -q 'CA:TRUE'"
for n in kamailio api; do
  check "$n verifies against ca" "openssl verify -CAfile $OUT/ca.crt $OUT/$n.crt"
  check "$n CN is service name" "openssl x509 -in $OUT/$n.crt -noout -subject | grep -q 'CN *= *$n\$'"
  check "$n SAN has DNS:$n" "openssl x509 -in $OUT/$n.crt -noout -ext subjectAltName | grep -q 'DNS:$n'"
  check "$n EKU server+client" "openssl x509 -in $OUT/$n.crt -noout -ext extendedKeyUsage | grep -q 'TLS Web Server Authentication, TLS Web Client Authentication'"
  check "$n not a CA" "openssl x509 -in $OUT/$n.crt -noout -ext basicConstraints | grep -q 'CA:FALSE'"
  check "$n key mode 600" "[ \"\$(stat -c %a $OUT/$n.key)\" = 600 ]"
  check "$n key matches cert" "[ -s $OUT/$n.key ] && [ \"\$(openssl pkey -in $OUT/$n.key -pubout)\" = \"\$(openssl x509 -in $OUT/$n.crt -noout -pubkey)\" ]"
done
check "kamailio SAN has LAN IP" "openssl x509 -in $OUT/kamailio.crt -noout -ext subjectAltName | grep -q 'IP Address:192.0.2.10'"
check "no csr left behind" "! ls $OUT/*.csr"

ca_fp=$(openssl x509 -in "$OUT/ca.crt" -noout -fingerprint)
old_serial=$(openssl x509 -in "$OUT/api.crt" -noout -serial)
sh "$here/pki/issue.sh" api >/dev/null 2>&1
check "rotation keeps the CA" "[ -n '$ca_fp' ] && [ \"\$(openssl x509 -in $OUT/ca.crt -noout -fingerprint)\" = '$ca_fp' ]"
check "rotation reissues the cert" "[ \"\$(openssl x509 -in $OUT/api.crt -noout -serial)\" != '$old_serial' ]"

check "rejects bad name" "! sh $here/pki/issue.sh ../evil"
check "rejects bad SAN" "! sh $here/pki/issue.sh 'api:DNS:a;id'"
check "rejects SAN without type" "! sh $here/pki/issue.sh api:localhost"

rm -rf "$OUT"
exit $fail
