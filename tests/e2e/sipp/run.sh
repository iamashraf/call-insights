#!/bin/sh
# Kamailio checks with SIPp. Needs kamailio and fake-freeswitch running.
# usage: run.sh basic | brute | flood     (kamailio + fake-freeswitch)
#        run.sh freeswitch                (kamailio + real freeswitch + esl-proxy)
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
  # A failure of the test harness itself must never count as an expected failure.
  if grep -q 'TLS_init_context\|Unable to\|No such file' /tmp/out; then flunk "$name (harness error)"; return; fi
  if [ $got = "$want" ]; then pass "$name"; else flunk "$name"; fi
}
# sipp over TLS with a dev-CA client cert: "freeswitch", or "api" to stand in for a softphone.
# SIPp always loads a client cert in TLS mode, so cert-less clients are checked with openssl.
# TLS is terminated by socat (verifying Kamailio's cert and name); SIPp speaks TCP to it.
sip() {
  port=$1 ident=$2; shift 2
  rm -f /tmp/err.log
  socat TCP-LISTEN:${LPORT:-15000},bind=127.0.0.1,reuseaddr \
    "OPENSSL:$K:$port,cafile=$SEC/ca.crt,cert=$SEC/$ident.crt,key=$SEC/$ident.key,verify=1,commonname=kamailio" &
  tunnel=$!
  sleep 0.3
  sipp 127.0.0.1:${LPORT:-15000} -t t1 -m 1 -timeout 10s -timeout_error -nostdin -trace_err -error_file /tmp/err.log "$@"
  rc=$?
  kill $tunnel 2>/dev/null; wait $tunnel 2>/dev/null
  [ -s /tmp/err.log ] && tail -n 3 /tmp/err.log
  return $rc
}
# Sends one OPTIONS over TLS without a client cert; prints the status line if any.
options_nocert() {
  printf 'OPTIONS sip:kamailio SIP/2.0\r\nVia: SIP/2.0/TLS 127.0.0.1:5999;branch=z9hG4bK-1\r\nFrom: <sip:probe@kamailio>;tag=1\r\nTo: <sip:kamailio>\r\nCall-ID: nocert-1\r\nCSeq: 1 OPTIONS\r\nMax-Forwards: 70\r\nContent-Length: 0\r\n\r\n' \
    | timeout 5 openssl s_client -quiet -connect "$K:$1" -CAfile "$SEC/ca.crt" 2>/dev/null | head -n 1 | grep 'SIP/2.0'
}
pw() { cat "$SEC/sip_password_$1"; }
# TLS 1.1 with the client's security level lowered so the client really offers it: the
# server, not the client, must refuse it with a protocol_version alert.
tls11_refused() {
  timeout 8 openssl s_client -connect "$1" -tls1_1 -cipher 'DEFAULT:@SECLEVEL=0' </dev/null 2>&1 \
    | grep -qi 'alert protocol version'
}

case ${1:-basic} in
basic)
  expect 0 "TLS 1.2 handshake to 5061" sh -c "openssl s_client -connect $K:5061 -tls1_2 -CAfile $SEC/ca.crt -verify_return_error </dev/null"
  expect 0 "TLS 1.1 offer gets a protocol_version alert from Kamailio" tls11_refused $K:5061
  expect 1 "no plain SIP on 5060/tcp" nc -z -w 2 $K 5060
  expect 1 "plain TCP SIP on 5061 gets nothing" sipp "$K:5061" -t t1 -sf $S/options.xml -m 1 -timeout 5s -timeout_error -nostdin
  expect 0 "REGISTER 1001 with the right password" sip 5061 api -sf $S/reg_ok.xml -key user 1001 -au 1001 -ap "$(pw 1001)"
  expect 0 "REGISTER 1001 with a wrong password is rejected" sip 5061 api -sf $S/reg_bad.xml -key user 1001 -au 1001 -ap wrong
  expect 1 "REGISTER as 2000 with 1001's credentials is refused" sip 5061 api -sf $S/reg_ok.xml -key user 2000 -au 1001 -ap "$(pw 1001)"
  expect 0 "INVITE without credentials is challenged" sip 5061 api -sf $S/inv_challenge.xml -key user 1001 -s 1000
  # Auth runs before the "is it for us" check, so only an authenticated call shows the alias works.
  sed 's/sip:\[service\]@kamailio SIP/sip:[service]@127.0.0.1:5061 SIP/' $S/uac_auth.xml > /tmp/uac_local.xml
  expect 0 "authenticated INVITE to 1000@127.0.0.1:5061 is local and reaches FreeSWITCH" \
    sip 5061 api -sf /tmp/uac_local.xml -key user 1001 -s 1000 -au 1001 -ap "$(pw 1001)"
  expect 0 "a forged in-dialog BYE with no known dialog is refused (403)" \
    sip 5061 api -sf $S/indialog_spoof.xml -key user 1001
  expect 0 "forged X-, P-Asserted-Identity, Remote-Party-ID, P-Preferred-Identity are stripped" \
    sip 5061 api -sf $S/uac_spoof.xml -key user 1001 -s 1000 -au 1001 -ap "$(pw 1001)"
  expect 0 "a dev-CA cert that is not freeswitch is still challenged" sip 5061 api -sf $S/inv_challenge.xml -key user 1001 -s 1000
  expect 0 "authenticated INVITE to 1000 reaches FreeSWITCH" sip 5061 api -sf $S/uac_auth.xml -key user 1001 -s 1000 -au 1001 -ap "$(pw 1001)"
  expect 0 "FreeSWITCH cert on 5062 is trusted without digest" sip 5062 freeswitch -sf $S/uac_trusted.xml -key user gen -s 5000
  expect 1 "another dev-CA cert on 5062 gets nothing" sip 5062 api -sf $S/uac_trusted.xml -key user gen -s 5000
  expect 0 "no client cert on 5061: OPTIONS answered" options_nocert 5061
  expect 1 "no client cert on 5062: nothing answered" options_nocert 5062
  # A registered softphone gets the call over its own registration connection (it has no
  # reachable address of its own); it answers through its -oocsf scenario.
  LPORT=15001 sip 5061 api -sf $S/reg_hold.xml -oocsf $S/uas.xml -key user 2000 -au 2000 -ap "$(pw 2000)" \
    -key contact "sip:2000@127.0.0.1:5060;transport=tls" -timeout 30s >/tmp/uas.out 2>&1 &
  uas=$!
  sleep 3
  expect 0 "INVITE 1001 -> 2000 is answered by the registered softphone, then BYE" \
    sip 5061 api -sf $S/uac_auth.xml -key user 1001 -s 2000 -au 1001 -ap "$(pw 1001)"
  if wait $uas; then pass "2000 registered and stayed up"; else cp /tmp/uas.out /tmp/out; flunk "2000 registered and stayed up"; fi
  ;;
brute)
  # Positive control first, so a broken harness cannot pass the lockout checks.
  expect 0 "before: the right password works" sip 5061 api -sf $S/reg_ok.xml -key user 1001 -au 1001 -ap "$(pw 1001)"
  for i in 1 2 3 4 5 6; do sip 5061 api -sf $S/reg_bad.xml -key user 1001 -au 1001 -ap "wrong$i" >/dev/null 2>&1; done
  expect 1 "after 6 bad passwords for 1001, 1001 is locked out" sip 5061 api -sf $S/reg_ok.xml -key user 1001 -au 1001 -ap "$(pw 1001)"
  # All phones behind the podman port forwarder share one source IP.
  expect 0 "2000 on the same IP still registers" sip 5061 api -sf $S/reg_ok.xml -key user 2000 -au 2000 -ap "$(pw 2000)"
  # Guessing across many user names hits the per-IP ceiling (20 failures).
  for u in 9001 9002 9003 9004 9005 9006 9007 9008 9009 9010 9011 9012 9013 9014 9015; do
    sip 5061 api -sf $S/reg_bad.xml -key user $u -au $u -ap x >/dev/null 2>&1
  done
  expect 1 "after the per-IP ceiling, 2000 is refused too" sip 5061 api -sf $S/reg_ok.xml -key user 2000 -au 2000 -ap "$(pw 2000)"
  ;;
flood)
  expect 0 "before: one OPTIONS is answered" sip 5061 api -sf $S/options.xml
  expect 1 "an OPTIONS flood gets dropped" sip 5061 api -sf $S/options.xml -r 300 -m 900 -timeout 20s
  ;;
freeswitch)
  expect 0 "INVITE 1000 is answered by FreeSWITCH with SDES SRTP" \
    sip 5061 api -sf $S/uac_auth.xml -key user 1001 -s 1000 -au 1001 -ap "$(pw 1001)"
  expect 0 "an offer without SRTP is refused (488)" \
    sip 5061 api -sf $S/uac_plain.xml -key user 1001 -s 1000 -au 1001 -ap "$(pw 1001)"
  fs_options() {
    printf 'OPTIONS sip:freeswitch:5081 SIP/2.0\r\nVia: SIP/2.0/TLS 127.0.0.1:5999;branch=z9hG4bK-fs1\r\nFrom: <sip:probe@kamailio>;tag=1\r\nTo: <sip:freeswitch>\r\nCall-ID: fsopt-1\r\nCSeq: 1 OPTIONS\r\nMax-Forwards: 70\r\nContent-Length: 0\r\n\r\n' \
      | timeout 8 openssl s_client -quiet -connect freeswitch:5081 -CAfile "$SEC/ca.crt" -cert "$SEC/$1.crt" -key "$SEC/$1.key" 2>/dev/null \
      | head -n 1 | grep -q 'SIP/2.0'
  }
  expect 0 "FreeSWITCH 5081 answers a peer with the kamailio cert" fs_options kamailio
  expect 1 "FreeSWITCH 5081 refuses another dev-CA cert" fs_options api
  expect 0 "TLS 1.1 offer gets a protocol_version alert from FreeSWITCH" tls11_refused freeswitch:5081
  P=$(cat "$SEC/esl_password")
  NOUUID=00000000-0000-0000-0000-000000000000
  # Sends ESL commands through esl-proxy with a client cert; the transcript goes to /tmp/esl.out.
  esl_out() {
    ident=$1; shift
    { for c in "$@"; do printf '%s\n\n' "$c"; sleep 1; done; } | timeout 8 openssl s_client -quiet -connect freeswitch:8022 \
      -servername freeswitch -verify_return_error -CAfile "$SEC/ca.crt" -cert "$SEC/$ident.crt" -key "$SEC/$ident.key" \
      >/tmp/esl.out 2>/dev/null
    return 0
  }
  denied() { grep -c 'permission denied' /tmp/esl.out; }
  esl_rec() {
    esl_out rec-controller "userauth rec-controller@esl:$P" "api uuid_exists $NOUUID" "api originate x" "api system id"
    grep -q '+OK accepted' /tmp/esl.out && grep -q 'false' /tmp/esl.out && [ "$(denied)" = 2 ]
  }
  esl_runner() {
    esl_out rec-controller "userauth scenario-runner@esl:$P" "api uuid_kill $NOUUID" "api audio_tap $NOUUID stop" "api system id"
    grep -q '+OK accepted' /tmp/esl.out && grep -q 'No such channel' /tmp/esl.out && [ "$(denied)" = 2 ]
  }
  esl_plain() { esl_out rec-controller "auth $P"; grep -q '+OK accepted' /tmp/esl.out; }
  esl_api_cert() { esl_out api "userauth rec-controller@esl:$P"; grep -q '+OK accepted' /tmp/esl.out; }
  expect 0 "ESL rec-controller user: uuid_exists allowed; originate and system denied" esl_rec
  expect 0 "ESL scenario-runner user: uuid_kill allowed; audio_tap and system denied" esl_runner
  expect 1 "ESL plain 'auth' with the shared password is refused" esl_plain
  expect 1 "ESL through esl-proxy refuses the api cert" esl_api_cert
  ;;
esac
exit $fail
