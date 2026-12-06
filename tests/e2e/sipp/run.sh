#!/bin/sh
set -u
S=/sipp
SEC=/run/secrets
K=kamailio
fail=0
cd /tmp

pass() { echo "ok   $1"; }
flunk() { echo "FAIL $1"; [ -s /tmp/out ] && tail -n 5 /tmp/out | sed 's/^/     /'; fail=1; }
expect() {
  want=$1 name=$2; shift 2
  if "$@" >/tmp/out 2>&1; then got=0; else got=1; fi
  if grep -q 'TLS_init_context\|Unable to\|No such file' /tmp/out; then flunk "$name (harness error)"; return; fi
  if [ $got = "$want" ]; then pass "$name"; else flunk "$name"; fi
}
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
options_nocert() {
  printf 'OPTIONS sip:kamailio SIP/2.0\r\nVia: SIP/2.0/TLS 127.0.0.1:5999;branch=z9hG4bK-1\r\nFrom: <sip:probe@kamailio>;tag=1\r\nTo: <sip:kamailio>\r\nCall-ID: nocert-1\r\nCSeq: 1 OPTIONS\r\nMax-Forwards: 70\r\nContent-Length: 0\r\n\r\n' \
    | timeout 5 openssl s_client -quiet -connect "$K:$1" -CAfile "$SEC/ca.crt" 2>/dev/null | head -n 1 | grep 'SIP/2.0'
}
pw() { cat "$SEC/sip_password_$1"; }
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
  sed 's/sip:\[service\]@kamailio SIP/sip:[service]@127.0.0.1:5061 SIP/' $S/uac_auth.xml > /tmp/uac_local.xml
  expect 0 "authenticated INVITE to 1000@127.0.0.1:5061 is local and reaches FreeSWITCH" \
    sip 5061 api -sf /tmp/uac_local.xml -key user 1001 -s 1000 -au 1001 -ap "$(pw 1001)"
  expect 0 "a forged in-dialog BYE with no known dialog is refused (403)" \
    sip 5061 api -sf $S/indialog_spoof.xml -key user 1001
  expect 0 "forged X-, P-Asserted-Identity, Remote-Party-ID, P-Preferred-Identity are stripped" \
    sip 5061 api -sf $S/uac_spoof.xml -key user 1001 -s 1000 -au 1001 -ap "$(pw 1001)"
  expect 0 "an in-dialog request redirected to another host is refused (403); the real BYE works" \
    sip 5061 api -sf $S/uac_hijack.xml -key user 1001 -s 1000 -au 1001 -ap "$(pw 1001)"
  expect 0 "a dev-CA cert that is not freeswitch is still challenged" sip 5061 api -sf $S/inv_challenge.xml -key user 1001 -s 1000
  expect 0 "authenticated INVITE to 1000 reaches FreeSWITCH" sip 5061 api -sf $S/uac_auth.xml -key user 1001 -s 1000 -au 1001 -ap "$(pw 1001)"
  expect 0 "FreeSWITCH cert on 5062 is trusted without digest" sip 5062 freeswitch -sf $S/uac_trusted.xml -key user gen -s 5000
  expect 1 "another dev-CA cert on 5062 gets nothing" sip 5062 api -sf $S/uac_trusted.xml -key user gen -s 5000
  expect 0 "no client cert on 5061: OPTIONS answered" options_nocert 5061
  expect 1 "no client cert on 5062: nothing answered" options_nocert 5062
  LPORT=15001 sip 5061 api -sf $S/reg_hold.xml -oocsf $S/uas.xml -key user 2000 -au 2000 -ap "$(pw 2000)" \
    -key contact "sip:2000@127.0.0.1:5060;transport=tls" -key xhdr "P-Asserted-Identity: <sip:spoofed@example.com>" \
    -timeout 30s >/tmp/uas.out 2>&1 &
  uas=$!
  sleep 3
  expect 0 "INVITE 1001 -> 2000 is answered by the registered softphone (its forged P-Asserted-Identity stripped), then BYE" \
    sip 5061 api -sf $S/uac_auth.xml -key user 1001 -s 2000 -au 1001 -ap "$(pw 1001)"
  if wait $uas; then pass "2000 registered and stayed up"; else cp /tmp/uas.out /tmp/out; flunk "2000 registered and stayed up"; fi
  ;;
brute)
  expect 0 "before: the right password works" sip 5061 api -sf $S/reg_ok.xml -key user 1001 -au 1001 -ap "$(pw 1001)"
  for i in 1 2 3 4 5 6; do sip 5061 api -sf $S/reg_bad.xml -key user 1001 -au 1001 -ap "wrong$i" >/dev/null 2>&1; done
  expect 1 "after 6 bad passwords for 1001, 1001 is locked out" sip 5061 api -sf $S/reg_ok.xml -key user 1001 -au 1001 -ap "$(pw 1001)"
  expect 0 "2000 on the same IP still registers" sip 5061 api -sf $S/reg_ok.xml -key user 2000 -au 2000 -ap "$(pw 2000)"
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
  PR=$(cat "$SEC/esl_password_rec-controller")
  PS=$(cat "$SEC/esl_password_scenario-runner")
  U=0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0
  esl_out() {
    ident=$1 port=$2; shift 2
    { for c in "$@"; do printf '%s\n\n' "$c"; sleep 1; done; } | timeout 8 openssl s_client -quiet -connect "freeswitch:$port" \
      -servername freeswitch -verify_return_error -CAfile "$SEC/ca.crt" -cert "$SEC/$ident.crt" -key "$SEC/$ident.key" \
      >/tmp/esl.out 2>/dev/null
    return 0
  }
  jobs_ok() { [ "$(grep -c 'Reply-Text: +OK Job-UUID' /tmp/esl.out)" = "$1" ]; }
  esl_rec() { esl_out rec-controller 8022 "userauth rec-controller@esl:$PR" "bgapi uuid_exists $U"; grep -q '+OK accepted' /tmp/esl.out && jobs_ok 1; }
  esl_runner() {
    esl_out scenario-runner 8023 "userauth scenario-runner@esl:$PS" "event plain CHANNEL_ANSWER BACKGROUND_JOB" \
      "bgapi originate {$OV}$DEST &playback(/scenarios/billing-dispute/caller.wav)" "bgapi uuid_kill $U"
    grep -q '+OK accepted' /tmp/esl.out && grep -q 'event listener enabled' /tmp/esl.out && jobs_ok 2
  }
  runner_refuses() {
    esl_out scenario-runner 8023 "userauth scenario-runner@esl:$PS" "$1" "event plain CHANNEL_ANSWER BACKGROUND_JOB"
    grep -q '+OK accepted' /tmp/esl.out && ! grep -q 'event listener enabled' /tmp/esl.out
  }
  rec_refuses() { esl_out rec-controller 8022 "userauth rec-controller@esl:$PR" "$1" "bgapi uuid_exists $U"; grep -q '+OK accepted' /tmp/esl.out && jobs_ok 0; }
  OV="origination_uuid=$U,ignore_early_media=true,originate_timeout=30,rtp_secure_media=mandatory:AES_CM_128_HMAC_SHA1_80,origination_caller_id_number=1900,sip_h_X-Scenario=billing-dispute"
  DEST="sofia/generator/5000@kamailio:5062;transport=tls"
  expect 0 "ESL rec-controller: userauth and bgapi uuid_exists pass the filter" esl_rec
  expect 0 "ESL scenario-runner: userauth, subscription, originate and uuid_kill of that call pass" esl_runner
  expect 0 "uuid_kill of a call this session did not originate is refused" runner_refuses "bgapi uuid_kill $U"
  expect 0 "originate with api_on_answer is refused" runner_refuses "bgapi originate {$OV,api_on_answer=system id}$DEST &playback(/scenarios/billing-dispute/caller.wav)"
  expect 0 "originate with execute_on_answer is refused" runner_refuses "bgapi originate {$OV,execute_on_answer=system id}$DEST &playback(/scenarios/billing-dispute/caller.wav)"
  expect 0 "originate with &system() is refused" runner_refuses "bgapi originate {$OV}$DEST &system(id)"
  expect 0 "originate with \${global_getvar} is refused" runner_refuses "bgapi originate {$OV}$DEST &playback(\${global_getvar(esl_admin_password)})"
  expect 0 "audio_tap with \${global_getvar} in metadata is refused" rec_refuses \
    "bgapi audio_tap $U start wss://tap-receiver:9300/tap {\"metadata\":{\"caller\":\"\${global_getvar(x)}\"}}"
  expect 0 "an extra header line is refused" runner_refuses "bgapi uuid_kill $U
Content-Length: 5"
  expect 0 "rec-controller commands are refused on the scenario-runner port" runner_refuses "bgapi uuid_exists $U"
  esl_cross() { esl_out scenario-runner 8023 "userauth scenario-runner@esl:$PR"; grep -q '+OK accepted' /tmp/esl.out; }
  expect 1 "each ESL user has its own password (rec-controller's fails for scenario-runner)" esl_cross
  esl_plain() { esl_out rec-controller 8022 "auth $PR"; grep -q '+OK accepted' /tmp/esl.out; }
  expect 1 "ESL plain 'auth' is refused" esl_plain
  esl_api_cert() { esl_out api 8022 "userauth rec-controller@esl:$PR"; grep -q '+OK accepted' /tmp/esl.out; }
  expect 1 "esl-proxy refuses the api cert" esl_api_cert
  esl_wrong_port() { esl_out rec-controller 8023 "userauth rec-controller@esl:$PR"; grep -q '+OK accepted' /tmp/esl.out; }
  expect 1 "the scenario-runner ESL port refuses the rec-controller cert" esl_wrong_port
  ;;
tapcall)
  U=$(cat /proc/sys/kernel/random/uuid)
  OV="origination_uuid=$U,ignore_early_media=true,originate_timeout=30,rtp_secure_media=mandatory:AES_CM_128_HMAC_SHA1_80,origination_caller_id_number=1900,sip_h_X-Scenario=tapcheck"
  { printf 'userauth scenario-runner@esl:%s\n\n' "$(cat "$SEC/esl_password_scenario-runner")"; sleep 1
    printf 'bgapi originate {%s}sofia/generator/5000@kamailio:5062;transport=tls &playback(/scenarios/tapcheck/caller.wav)\n\n' "$OV"; sleep 2
  } | timeout 8 openssl s_client -quiet -connect freeswitch:8023 -servername freeswitch -verify_return_error \
      -CAfile "$SEC/ca.crt" -cert "$SEC/scenario-runner.crt" -key "$SEC/scenario-runner.key" >/tmp/out 2>/dev/null
  if grep -q 'Reply-Text: +OK Job-UUID' /tmp/out; then pass "originate $U accepted"; else flunk "originate $U accepted"; fi
  ;;
esac
exit $fail
