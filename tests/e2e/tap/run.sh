#!/bin/sh
# make e2e-tap: drives every mod_audio_tap feature on the running stack (compose project $PROJECT), then
# check.py asserts the saved evidence. Calls are scenario 5000 calls placed with fs_cli inside the
# freeswitch container (test only; the esl-filter is not involved or changed). No model is used:
# tap-receiver runs with LIVE_MAX_CALLS=0 and insights-worker is stopped; both are restored at exit,
# after the test calls' folders and api rows are removed so the worker does not analyse them
# and the call list keeps only real calls.
set -u
PODMAN=${PODMAN:-podman}
COMPOSE=${COMPOSE:-podman compose}
P=${PROJECT:-call-insights}
CONFERENCE=${CONFERENCE:-off}
FS=${P}_freeswitch_1
TR=${P}_tap-receiver_1
WK=${P}_insights-worker_1
RC=${P}_rec-controller_1
EXTRA=
PY_IMG=localhost/call-insights-api
SIPP_IMG=localhost/call-insights-sipp
HERE=$PWD/tests/e2e/tap
OUT=$PWD/build/e2e-tap/$(date +%Y%m%d-%H%M%S)
DEST='sofia/generator/5000@kamailio:5062;transport=tls'
PLAY='&playback(/scenarios/livetap/caller.wav)'
FS_SVCS="freeswitch esl-filter esl-proxy esl-proxy-runner"
EVENTS="audio_tap::connect audio_tap::reconnect audio_tap::connect_failed audio_tap::disconnect audio_tap::overrun audio_tap::server_message audio_tap::stopped"
mkdir -p "$OUT/r" "$OUT/calls"
: >"$OUT/facts"
s=0

fs() { "$PODMAN" exec "$FS" sh -c 'fs_cli -H 127.0.0.1 -P 8021 -p "$(cat /run/freeswitch/esl_admin)" -x "$1"' sh "$1"; }
save() { fs "$2" >"$OUT/r/$1.txt" 2>&1; }
fact() { echo "$*" >>"$OUT/facts"; }
get() { sed -n "s/^$1 //p" "$OUT/facts" | head -n 1; }
ids() { sed -n "s/^[^ ]*\.$1 //p" "$OUT/facts"; }
now() { date +%s; }
box() { "$PODMAN" run --rm --cap-drop ALL --security-opt no-new-privileges --user 10001:10001 --network none "$@"; }
running() { [ "$("$PODMAN" inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" = true ]; }
label() { "$PODMAN" inspect -f "{{index .Config.Labels \"com.docker.compose.project.$1\"}}" "$TR" 2>/dev/null; }
# The files and folder the stack was started from, so a recreate changes only what we set.
compose() { (cd "$WD" && $COMPOSE -p "$P" $FILES "$@"); }
recreate() { compose $EXTRA up -d --no-deps --no-build --force-recreate "$@"; }
log_since() { i=0; until "$PODMAN" logs --since "$2" "$1" 2>&1 | grep -q "$3"; do i=$((i + 1)); [ $i -ge 90 ] && return 1; sleep 1; done; }
active() { fs "audio_tap stats" | sed -n 's/.*"active_taps":\([0-9]*\).*/\1/p'; }
same_image() { [ "$("$PODMAN" inspect -f '{{.Image}}' "$1" 2>/dev/null)" = "$("$PODMAN" image inspect -f '{{.Id}}' "$2" 2>/dev/null)" ]; }
wait_tap() { i=0; until fs "audio_tap $1 status $2" | grep -q "\"state\":\"$3\""; do i=$((i + 1)); [ $i -ge "$4" ] && return 1; sleep 1; done; }

call() { # label cid [app]: places a scenario call; the generator leg plays caller.wav (440 Hz)
  g=$(uuidgen | tr 'A-Z' 'a-z')
  fs "bgapi originate {origination_uuid=$g,ignore_early_media=true,originate_timeout=30,rtp_secure_media=mandatory:AES_CM_128_HMAC_SHA1_80,origination_caller_id_number=$2,sip_h_X-Scenario=livetap}$DEST ${3:-$PLAY}" >/dev/null
  fact "$1.g $g"
  fact "$1.cid $2"
}
legs() { # label cid: waits for the inbound leg (plays agent.wav, 1000 Hz) and rec-controller's tap on it
  I= i=0
  while [ -z "$I" ] && [ $i -lt 20 ]; do
    sleep 1; i=$((i + 1))
    I=$(fs "show channels like $2" | awk -F, '$2 == "inbound" {print $1; exit}')
  done
  G=$(get "$1.g")
  [ -n "$I" ] && fact "$1.i $I" && wait_tap "$I" default connected 15 && return 0
  echo "FAIL $1: no answered and tapped inbound leg for caller $2"; s=1; return 1
}
sofia_up() { i=0; until [ "$(fs "sofia status" | grep -c RUNNING)" -ge 2 ]; do i=$((i + 1)); [ $i -ge 60 ] && return 1; sleep 1; done; }
hangup() { fs "uuid_kill $1" >/dev/null; sleep 2; }

settle() { # hangs up what is left, then waits for rec-controller's metadata.json of every inbound leg
  for g in $(ids g); do fs "uuid_kill $g" >/dev/null 2>&1; done
  u=$(ids i); [ -n "$u" ] || return 0
  box -v "${P}_calls-data:/data:ro" --entrypoint sh "$PY_IMG" -c 'for t in $(seq 90); do ok=1
      for u; do ls /data/*/*/*/"$u"/metadata.json >/dev/null 2>&1 || ok=0; done
      [ $ok = 1 ] && exit 0; sleep 1; done; exit 1' sh $u || { echo "FAIL metadata.json missing for a test call after 90 s"; s=1; }
}
collect() { # copies the test calls' folders to $OUT/calls
  [ -z "${collected:-}" ] || return 0; collected=1
  settle
  u=$(ids i; ids g); [ -n "$u" ] || return 0
  box -v "${P}_calls-data:/data:ro" --entrypoint sh "$PY_IMG" -c 'mkdir /tmp/c && cd /data
      for u; do for d in ./*/*/*/"$u"; do [ -d "$d" ] && cp -r "$d" /tmp/c/; done; done; tar cf - -C /tmp/c .' sh $u \
    | tar xf - -C "$OUT/calls"
  chmod -R a+rX "$OUT"
}
cleanup() {
  trap - EXIT
  "$PODMAN" unpause "$TR" >/dev/null 2>&1; "$PODMAN" start "$TR" >/dev/null 2>&1
  collect
  "$PODMAN" exec "$FS" touch /tmp/livetap.stop >/dev/null 2>&1
  # rec-controller retries a job for about 62 s. A retry that reached the restarted worker would fail
  # on the deleted folder and recreate the call's api row, so wait until it gives up on each one.
  if [ "${worker_was:-}" = true ]; then
    for i in $(ids i); do log_since "$RC" "$T0" "job not accepted.*$i" || echo "note rec-controller still retrying $i"; done
  fi
  u=$(ids i; ids g)
  [ -z "$u" ] || box -v "${P}_calls-data:/data" --entrypoint sh "$PY_IMG" -c 'cd /data && for u; do rm -rf ./*/*/*/"$u"; done' sh $u \
    && echo "note removed the test calls' folders from ${P}_calls-data (copies in $OUT/calls)"
  [ -z "$u" ] || if r=$(box -v "${P}_calls-data:/data" -v "$HERE:/tap:ro,Z" --entrypoint python "$PY_IMG" \
    /tap/check.py forget /data/api.sqlite3 $u 2>&1); then echo "note $r"
  else echo "FAIL test call rows not removed from the api database: $r"; s=1; fi
  if [ -n "${LIVE0:-}" ]; then
    export LIVE_MAX_CALLS="$LIVE0"; EXTRA=
    recreate tap-receiver >/dev/null 2>&1 && echo "note tap-receiver recreated with LIVE_MAX_CALLS=$LIVE0" \
      || { echo "FAIL tap-receiver not restored: recreate it in project $P"; s=1; }
  fi
  if [ "$CONFERENCE" = on ]; then
    EXTRA=; recreate $FS_SVCS >/dev/null 2>&1 && echo "note freeswitch recreated without the conference override" \
      || { echo "FAIL freeswitch not restored: recreate $FS_SVCS in project $P"; s=1; }
  fi
  [ "${worker_was:-}" = true ] && "$PODMAN" start "$WK" >/dev/null && echo "note insights-worker started again"
  echo "evidence: $OUT"
  exit $s
}

# --- preflight: the stack must already run as project $P
for c in "$FS" "$TR" "$RC"; do running "$c" || { echo "FAIL $c is not running; start the stack as project $P"; exit 1; }; done
fs "audio_tap version" | grep -q '^0\.1\.0' || { echo "FAIL mod_audio_tap 0.1.0 is not loaded in $FS"; exit 1; }
WD=$(label working_dir) CF=$(label config_files)
[ -n "$WD" ] && [ -n "$CF" ] || { echo "FAIL $TR has no podman-compose labels; cannot recreate it"; exit 1; }
FILES=$(echo "$CF" | tr ',' '\n' | sed 's/^/-f /' | tr '\n' ' ')
same_image "$TR" localhost/call-insights-tap-receiver \
  || { echo "FAIL $TR runs an older image than localhost/call-insights-tap-receiver; a recreate would swap it"; exit 1; }
if [ "$CONFERENCE" = on ]; then
  same_image "$FS" localhost/call-insights-freeswitch && same_image "${P}_esl-filter_1" localhost/call-insights-esl-filter \
    || { echo "FAIL freeswitch or esl-filter runs an older image than its tag; a recreate would swap it"; exit 1; }
fi
"$PODMAN" image exists "$SIPP_IMG" || "$PODMAN" build -q -t "$SIPP_IMG" tests/e2e/sipp >/dev/null || exit 1
box -v "${P}_scenarios-build:/s" -v "$HERE:/tap:ro,Z" --entrypoint python "$PY_IMG" /tap/check.py tones /s/livetap || exit 1
MAX_TAPS=$(sed -n 's/.*name="max-taps" value="\([0-9]*\)".*/\1/p' freeswitch/conf/autoload_configs/audio_tap.conf.xml)

# --- no model during the run
T0=$(now)
trap cleanup EXIT
trap 'exit 1' INT TERM
LIVE0=$("$PODMAN" exec "$TR" printenv LIVE_MAX_CALLS 2>/dev/null || echo 2)
t=$(now)
export LIVE_MAX_CALLS=0
recreate tap-receiver >/dev/null && log_since "$TR" "$t" 'listening on 9300' \
  && [ "$("$PODMAN" exec "$TR" printenv LIVE_MAX_CALLS)" = 0 ] && echo "ok   tap-receiver runs with LIVE_MAX_CALLS=0 (no live whisper or chat)" \
  || { echo "FAIL tap-receiver not recreated with LIVE_MAX_CALLS=0"; exit 1; }
worker_was=$("$PODMAN" inspect -f '{{.State.Running}}' "$WK" 2>/dev/null)
[ "$worker_was" = true ] && "$PODMAN" stop -t 10 "$WK" >/dev/null && echo "note insights-worker stopped for the run"
if [ "$CONFERENCE" = on ]; then
  t=$(now)
  EXTRA="-f $HERE/compose.conference.yaml"
  export TAP_DIR="$HERE"
  recreate $FS_SVCS >/dev/null && log_since "$RC" "$t" 'ESL connected' \
    && fs "load mod_conference" | grep -q '^+OK' && sofia_up && echo "ok   freeswitch recreated with the test conference.conf.xml, mod_conference loaded" \
    || { echo "FAIL freeswitch not recreated with the conference override"; exit 1; }
fi
"$PODMAN" exec "$FS" rm -f /tmp/livetap.stop
"$PODMAN" exec "$FS" sh -c '{ printf "/event plain CUSTOM %s\n" "$1"; while [ ! -e /tmp/livetap.stop ]; do sleep 1; done; printf "/exit\n"; } \
  | fs_cli -H 127.0.0.1 -P 8021 -p "$(cat /run/freeswitch/esl_admin)" -n' sh "$EVENTS" >"$OUT/events.log" 2>&1 &
sleep 2
save run.stats0 "audio_tap stats"

echo "--- c1: three concurrent calls, status, stats, reload, refused unload"
save c1.stats0 "audio_tap stats"
call c1a 19911; call c1b 19912; call c1c 19913
if legs c1a 19911 && legs c1b 19912 && legs c1c 19913; then
  sleep 20 # past the first ping (ping-interval-s 15) and its pong
  for k in a b c; do save c1$k.mid "audio_tap $(get c1$k.i) status"; done
  save c1.mid-stats "audio_tap stats"
  save c1.reloadxml "reloadxml"; save c1.reload "audio_tap reload"; sleep 1
  save c1a.after-reload "audio_tap $(get c1a.i) status"
  save c1.unload "unload mod_audio_tap"; save c1.module "module_exists mod_audio_tap"
  fs "module_exists mod_audio_tap" | grep -q true || fs "load mod_audio_tap" >/dev/null
fi
for k in a b c; do hangup "$(get c1$k.g)"; done
save c1.stats1 "audio_tap stats"

echo "--- c2: pause, resume, DTMF"
if call c2 19921 && legs c2 19921; then
  sleep 3; t=$(now); save c2.pause "audio_tap $I pause"
  sleep 1; fs "uuid_send_dtmf $G 5" >/dev/null
  sleep 2; save c2.paused "audio_tap $I status"
  sleep 2; save c2.paused2 "audio_tap $I status"
  save c2.resume "audio_tap $I resume"; fact c2.pause_s $(($(now) - t))
  sleep 2; fs "uuid_send_dtmf $G 7" >/dev/null
  sleep 4; save c2.after "audio_tap $I status"
  hangup "$G"
fi

echo "--- c3: SIP hold from the far end, uuid_audio read mute"
if call c3 19931 && legs c3 19931; then
  sleep 3; t=$(now); save c3.hold "uuid_hold $G"
  sleep 2; save c3.held1 "audio_tap $I status"
  sleep 4; save c3.held2 "audio_tap $I status"
  save c3.unhold "uuid_hold off $G"; fact c3.hold_s $(($(now) - t))
  sleep 4; save c3.after "audio_tap $I status"
  save c3.stats0 "audio_tap stats"
  t=$(now); save c3.mute "uuid_audio $I start read mute 1"
  sleep 3; save c3.audio-muted "audio_tap $I status"
  save c3.unmute "uuid_audio $I stop"; fact c3.mute_s $(($(now) - t))
  save c3.stats1 "audio_tap stats"
  sleep 3; hangup "$G"
fi

echo "--- c4: generator leg: dialplan app, API errors, options, refused handshakes, stop reasons, max-taps"
if call c4 19941 'audio_tap:default,playback:/scenarios/livetap/caller.wav inline' && legs c4 19941; then
  wait_tap "$G" default connected 10; save c4.g-default "audio_tap $G status"
  save c4.version "audio_tap version"
  save c4.err-usage "audio_tap"
  save c4.err-nochannel "audio_tap $(uuidgen | tr 'A-Z' 'a-z') start default"
  save c4.err-notap "audio_tap $G status nosuch"
  save c4.err-badname "audio_tap $G start default {\"name\":\"bad/name\"}"
  save c4.err-badreason "audio_tap $G stop default bad/reason"
  save c4.err-dup "audio_tap $G start default"
  save c4.err-field "audio_tap $G start default {\"name\":\"f\",\"bogus\":1}"
  save c4.err-rate "audio_tap $G start default {\"name\":\"r\",\"rate\":11025}"
  save c4.err-ws "audio_tap $G start ws://tap-receiver:9300/tap {\"name\":\"w\"}"
  save c4.err-header "audio_tap $G start default {\"name\":\"h\",\"headers\":{\"Authorization\":\"x\"}}"
  save c4.x-start "audio_tap $G start default {\"name\":\"x\",\"rate\":8000,\"mix\":\"mono-caller\",\"metadata\":{\"case\":\"c4\"}}"
  save c4.d-start "audio_tap $G start default {\"name\":\"d\",\"subprotocol\":\"audio.drachtio.org\"}"
  # A dummy token: FreeSWITCH shows API arguments to every event socket listener (LIMITS, Secrets).
  save c4.b-start "audio_tap $G start default {\"name\":\"b\",\"auth\":{\"bearer\":\"e2e-wrong-token\"}}"
  ip=$("$PODMAN" exec "$FS" getent hosts tap-receiver | awk '{print $1; exit}')
  save c4.ip-start "audio_tap $G start wss://$ip:9300/tap {\"name\":\"ip\"}"
  save c4.q-start "audio_tap $G start wss://tap-receiver:9300/tap?k=e2e-query-secret {\"name\":\"q\"}"
  sleep 6
  for n in x d b ip q; do save c4.$n-status "audio_tap $G status $n"; done
  save c4.x-stop "audio_tap $G stop x"
  for n in d b ip q; do fs "audio_tap $G stop $n" >/dev/null; done
  save c4.stop-default "audio_tap $G stop default e2e.custom-1"
  i=0; until [ "$(active)" = 1 ] || [ $i -ge 10 ]; do sleep 1; i=$((i + 1)); done # only the inbound tap left
  fact c4.max_taps "$MAX_TAPS"; fact c4.max_before "$(active)"
  save c4.max-stats0 "audio_tap stats"
  # Named taps to a closed port until the first refusal, at most max-taps + 5.
  "$PODMAN" exec "$FS" sh -c 'p=$(cat /run/freeswitch/esl_admin) i=1
    while [ $i -le "$2" ]; do
      r=$(fs_cli -H 127.0.0.1 -P 8021 -p "$p" -x "audio_tap $1 start wss://127.0.0.1:9/tap {\"name\":\"m$i\"}")
      case $r in +OK*) ;; *) echo "$r"; break ;; esac
      i=$((i + 1)); done; echo "started $((i - 1))"' sh "$G" $((${MAX_TAPS:-0} + 5)) >"$OUT/r/c4.max-fill.txt" 2>&1
  save c4.max-stats1 "audio_tap stats"
  save c4.m1-status "audio_tap $G status m1"
  hangup "$G"
fi

echo "--- c5: tap-receiver restart mid-call (overrun, reconnect, resume)"
if call c5 19951 && legs c5 19951; then
  save c5.stats0 "audio_tap stats"
  sleep 3; save c5.up "audio_tap $I status"
  "$PODMAN" stop -t 10 "$TR" >/dev/null
  sleep 2; save c5.down "audio_tap $I status"
  sleep 6; "$PODMAN" start "$TR" >/dev/null
  wait_tap "$I" default connected 60
  sleep 3; save c5.back "audio_tap $I status"; save c5.stats1 "audio_tap stats"
  hangup "$G"
fi

echo "--- c6: tap-receiver frozen 55 s while the tap is paused (ping timeout, pause replayed)"
if call c6 19961 && legs c6 19961; then
  save c6.stats0 "audio_tap stats"
  sleep 3; t=$(now); save c6.pause "audio_tap $I pause"
  sleep 1; "$PODMAN" pause "$TR" >/dev/null
  sleep 55; save c6.frozen "audio_tap $I status"
  "$PODMAN" unpause "$TR" >/dev/null
  wait_tap "$I" default connected 60
  sleep 2; save c6.resume "audio_tap $I resume"; fact c6.pause_s $(($(now) - t))
  sleep 3; save c6.back "audio_tap $I status"; save c6.stats1 "audio_tap stats"
  hangup "$G"
fi

echo "--- c7: tap-receiver refuses clients before the upgrade"
"$PODMAN" run --rm --cap-drop ALL --security-opt no-new-privileges --network "${P}_internal" \
  --secret call_insights_ca_crt,target=ca.crt \
  --secret call_insights_tls_crt_api,target=api.crt --secret call_insights_tls_key_api,target=api.key \
  --secret call_insights_tls_crt_freeswitch,target=fs.crt --secret call_insights_tls_key_freeswitch,target=fs.key \
  --entrypoint sh "$SIPP_IMG" -c '
  probe() {
    printf "GET /tap HTTP/1.1\r\nHost: tap-receiver\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: AAAAAAAAAAAAAAAAAAAAAA==\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: audio-tap.v1\r\n\r\n" \
      | timeout 8 openssl s_client -quiet -connect tap-receiver:9300 -servername tap-receiver -CAfile /run/secrets/ca.crt "$@" 2>/dev/null | head -n 1
  }
  echo "nocert $(probe)"
  echo "api $(probe -cert /run/secrets/api.crt -key /run/secrets/api.key)"
  echo "freeswitch $(probe -cert /run/secrets/fs.crt -key /run/secrets/fs.key)"' >"$OUT/r/c7.probes.txt" 2>&1

echo "--- c8: conference mute and hold"
if [ "$CONFERENCE" != on ]; then
  fact "skip.c8 needs CONFERENCE=on, which recreates freeswitch with tests/e2e/tap/compose.conference.yaml"
elif call c8 19981 '&conference(livetap@default)' && legs c8 19981; then
  save c8.start "audio_tap $G start default"; wait_tap "$G" default connected 10
  save c8.stats0 "audio_tap stats"
  sleep 3; t=$(now); save c8.mute "conference livetap mute all"
  sleep 3; save c8.muted "audio_tap $G status"
  save c8.unmute "conference livetap unmute all"; fact c8.mute_s $(($(now) - t))
  sleep 3; t=$(now); save c8.hold "conference livetap hold all"
  sleep 3; save c8.held "audio_tap $G status"
  save c8.unhold "conference livetap unhold all"; fact c8.hold_s $(($(now) - t))
  sleep 3; save c8.after "audio_tap $G status"; save c8.stats1 "audio_tap stats"
  hangup "$G"
fi

save run.stats1 "audio_tap stats"
collect
"$PODMAN" exec "$FS" touch /tmp/livetap.stop
sleep 2
box -v "$HERE:/tap:ro,Z" -v "$OUT:/out:ro,Z" --entrypoint python "$PY_IMG" /tap/check.py verify /out || s=1
exit $s
