#!/bin/sh
# Kamailio checks with SIPp. Needs kamailio and fake-freeswitch running.
# usage: run.sh basic | brute | flood
# brute and flood get the source IP blocked, so each runs in a fresh container.
set -u
S=/sipp
SEC=/run/secrets
K=kamailio
fail=0
cd /tmp

pass() { echo "ok   $1"; }
flunk() { echo "FAIL $1"; [ -s /tmp/out ] && tail -n 5 /tmp/out | sed 's/^/     /'; fail=1; }
# expect 0|1 "name" cmd...: 0 = command must succeed, 1 = it must fail
expect() {
  want=$1 name=$2; shift 2
  if "$@" >/tmp/out 2>&1; then got=0; else got=1; fi
  if [ $got = "$want" ]; then pass "$name"; else flunk "$name"; fi
}
# sipp over TLS. Identity: none (softphone), or "freeswitch"/"api" for a dev-CA client cert.
sip() {
  port=$1 ident=$2; shift 2
  cert=""
  [ "$ident" = none ] || cert="-tls_cert $SEC/$ident.crt -tls_key $SEC/$ident.key"
  # shellcheck disable=SC2086
  sipp "$K:$port" -t l1 -tls_ca "$SEC/ca.crt" $cert -m 1 -timeout 10s -timeout_error \
    -nostdin -trace_err -error_file /tmp/err.log "$@"
}
pw() { cat "$SEC/sip_password_$1"; }

case ${1:-basic} in
basic)
  expect 0 "TLS 1.2 handshake to 5061" sh -c "openssl s_client -connect $K:5061 -tls1_2 -CAfile $SEC/ca.crt -verify_return_error </dev/null"
  expect 1 "TLS 1.1 is refused" sh -c "openssl s_client -connect $K:5061 -tls1_1 -CAfile $SEC/ca.crt </dev/null"
  expect 1 "no plain SIP on 5060/tcp" nc -z -w 2 $K 5060
  expect 1 "plain TCP SIP on 5061 gets nothing" sipp "$K:5061" -t t1 -sf $S/options.xml -m 1 -timeout 5s -timeout_error -nostdin
  expect 0 "REGISTER 1001 with the right password" sip 5061 none -sf $S/reg_ok.xml -key user 1001 -au 1001 -ap "$(pw 1001)"
  expect 0 "REGISTER 1001 with a wrong password is rejected" sip 5061 none -sf $S/reg_bad.xml -key user 1001 -au 1001 -ap wrong
  expect 1 "REGISTER as 2000 with 1001's credentials is refused" sip 5061 none -sf $S/reg_ok.xml -key user 2000 -au 1001 -ap "$(pw 1001)"
  expect 0 "INVITE without credentials is challenged" sip 5061 none -sf $S/inv_challenge.xml -key user 1001 -s 1000
  expect 0 "a dev-CA cert that is not freeswitch is still challenged" sip 5061 api -sf $S/inv_challenge.xml -key user 1001 -s 1000
  expect 0 "authenticated INVITE to 1000 reaches FreeSWITCH" sip 5061 none -sf $S/uac_auth.xml -key user 1001 -s 1000 -au 1001 -ap "$(pw 1001)"
  expect 0 "FreeSWITCH cert on 5062 is trusted without digest" sip 5062 freeswitch -sf $S/uac_trusted.xml -key user gen -s 5000
  expect 1 "another dev-CA cert on 5062 gets nothing" sip 5062 api -sf $S/uac_trusted.xml -key user gen -s 5000
  expect 1 "no client cert on 5062 gets nothing" sip 5062 none -sf $S/uac_trusted.xml -key user gen -s 5000
  # A registered softphone receives the call on its own registration connection.
  sip 5061 none -sf $S/uas_reg.xml -key user 2000 -au 2000 -ap "$(pw 2000)" -timeout 20s >/tmp/uas.out 2>&1 &
  uas=$!
  sleep 2
  expect 0 "INVITE 1001 -> 2000 is placed" sip 5061 none -sf $S/uac_auth.xml -key user 1001 -s 2000 -au 1001 -ap "$(pw 1001)"
  if wait $uas; then pass "registered 2000 answered over its own connection"; else cp /tmp/uas.out /tmp/out; flunk "registered 2000 answered over its own connection"; fi
  ;;
brute)
  for i in 1 2 3 4 5 6; do sip 5061 none -sf $S/reg_bad.xml -key user 1001 -au 1001 -ap "wrong$i" >/dev/null 2>&1; done
  expect 1 "after 6 bad passwords the right one is refused (IP banned)" sip 5061 none -sf $S/reg_ok.xml -key user 1001 -au 1001 -ap "$(pw 1001)"
  ;;
flood)
  expect 1 "an OPTIONS flood gets dropped" sipp "$K:5061" -t l1 -tls_ca "$SEC/ca.crt" -sf $S/options.xml -r 300 -m 900 -timeout 20s -nostdin
  ;;
esac
exit $fail
