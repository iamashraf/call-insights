#!/bin/sh
# Checks pki/issue.sh. Runs inside the pki tool image: sh tests/e2e/test_pki.sh
set -u
fail=0
ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; fail=1; }
check() { if eval "$2" >/dev/null 2>&1; then ok "$1"; else bad "$1"; fi; }

here=$(cd "$(dirname "$0")/../.." && pwd)
OUT=$(mktemp -d); export OUT
sh "$here/pki/issue.sh" kamailio:IP:192.168.1.10,DNS:localhost api >/dev/null 2>&1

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
check "kamailio SAN has LAN IP" "openssl x509 -in $OUT/kamailio.crt -noout -ext subjectAltName | grep -q 'IP Address:192.168.1.10'"
check "no csr left behind" "! ls $OUT/*.csr"

ca_fp=$(openssl x509 -in "$OUT/ca.crt" -noout -fingerprint)
old_serial=$(openssl x509 -in "$OUT/api.crt" -noout -serial)
sh "$here/pki/issue.sh" api >/dev/null 2>&1
check "rotation keeps the CA" "[ -n '$ca_fp' ] && [ \"\$(openssl x509 -in $OUT/ca.crt -noout -fingerprint)\" = '$ca_fp' ]"
check "rotation reissues the cert" "[ \"\$(openssl x509 -in $OUT/api.crt -noout -serial)\" != '$old_serial' ]"

check "rejects bad name" "! sh $here/pki/issue.sh ../evil"
check "rejects bad SAN" "! sh $here/pki/issue.sh 'api:DNS:a;id'"
check "rejects SAN without type" "! sh $here/pki/issue.sh api:localhost"

# Name constraints: sign leaves straight from the CA, as a thief of ca.key would.
mint() { # name SAN -> $OUT/$1.crt
  openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout "$OUT/$1.key" -out "$OUT/$1.csr" -subj "/CN=$1" 2>/dev/null
  printf '%s\n' "basicConstraints=critical,CA:FALSE" "extendedKeyUsage=serverAuth" "subjectAltName=$2" > "$OUT/$1.ext"
  openssl x509 -req -in "$OUT/$1.csr" -CA "$OUT/ca.crt" -CAkey "$OUT/ca.key" -days 1 -sha256 -extfile "$OUT/$1.ext" -out "$OUT/$1.crt" 2>/dev/null
}
mint ok-dns DNS:call-analytics.localhost,IP:127.0.0.1; mint evil-dns DNS:evil.example.com
mint evil-ip IP:8.8.8.8; mint evil-sub DNS:www.call-analytics.localhost.evil.com; mint evil-v6 IP:2001:db8::1
check "permitted names verify" "openssl verify -CAfile $OUT/ca.crt $OUT/ok-dns.crt"
for n in evil-dns evil-ip evil-sub evil-v6; do
  check "$n is rejected by the CA constraints" "! openssl verify -CAfile $OUT/ca.crt $OUT/$n.crt"
done
check "issue.sh refuses a name outside the constraints" "! OUT=$OUT sh $here/pki/issue.sh nope:DNS:evil.example.com"
check "ca has critical nameConstraints" "openssl x509 -in $OUT/ca.crt -noout -text | grep -A3 'Name Constraints: critical' | grep -q 'DNS:localhost'"
check "ca pathlen 0" "openssl x509 -in $OUT/ca.crt -noout -text | grep -q 'pathlen:0'"
check "ca lifetime is 800-825 days" "openssl x509 -in $OUT/ca.crt -noout -checkend $((800*86400)) && ! openssl x509 -in $OUT/ca.crt -noout -checkend $((826*86400))"
check "leaf lifetime is 180 days" "openssl x509 -in $OUT/api.crt -noout -checkend $((170*86400)) && ! openssl x509 -in $OUT/api.crt -noout -checkend $((181*86400))"

rm -rf "$OUT"
exit $fail
