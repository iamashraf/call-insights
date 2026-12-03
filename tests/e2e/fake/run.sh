#!/bin/sh
# make e2e-fake: live audio from mod_audio_tap through the app, with fake model endpoints.
# A scenario loopback call (generator leg plays 440 Hz, the 5000 leg plays 1000 Hz) goes
# through Kamailio; rec-controller starts the tap over ESL; tap-receiver stores it;
# insights-worker analyses it against tests/e2e/fake/fake_models.py.
# Needs FAKE (the compose command with compose.fake.yaml) and RUN from the Makefile.
set -u
: "${FAKE:?} ${RUN:?}"
PODMAN=${PODMAN:-podman}
FS=call-insights_freeswitch_1
RUNNER_IMG=localhost/call-insights-scenario-runner
SVCS="kamailio freeswitch esl-filter esl-proxy esl-proxy-runner rec-controller tap-receiver insights-worker api ui fake-models"
API_IMG=localhost/call-insights-api
s=0
fail() { echo "FAIL $1"; s=1; }
# Containers that share freeswitch's network namespace go first, or podman refuses to remove it.
cleanup() {
  # LOGDIR (optional): keep each container's log for debugging.
  [ -n "${LOGDIR:-}" ] && for c in $SVCS; do "$PODMAN" logs "call-insights_${c}_1" >"$LOGDIR/$c.log" 2>&1; done
  for c in esl-proxy esl-proxy-runner esl-filter $SVCS; do "$PODMAN" rm -f -t 2 "call-insights_${c}_1" >/dev/null 2>&1; done
}

# The only guard against the Mac's Ollama/whisper: no service may name them.
if $FAKE config | awk '/^services:/{s=1;next} /^[^ ]/{s=0} s' | grep -Eq '9443|11434|8178|host\.containers\.internal'; then
  echo "FAIL a service still points at the host's model endpoints"; exit 1
fi
echo "ok   compose config: no service names host.containers.internal, 9443, 11434 or 8178"

$FAKE build freeswitch esl-filter rec-controller tap-receiver insights-worker api ui scenario-runner || exit 1
$FAKE up -d $SVCS || { cleanup; exit 1; }
trap cleanup EXIT
$RUN --user 10001:10001 -v call-insights_scenarios-build:/s -v "$PWD/tests/e2e/fake:/fake:ro,Z" \
  --network none --entrypoint python $RUNNER_IMG /fake/check.py tones /s/tapcheck || exit 1
sleep 25
$PODMAN exec $FS sh -c 'fs_cli -H 127.0.0.1 -P 8021 -p "$(cat /run/freeswitch/esl_admin)" -x "module_exists mod_audio_tap"' \
  | grep -q true && echo "ok   mod_audio_tap is loaded" || fail "mod_audio_tap is loaded"

# Record the module's audio_tap::stopped events through fs_cli inside the freeswitch container.
ev=$(mktemp)
$PODMAN exec $FS sh -c '{ printf "/event plain CUSTOM audio_tap::stopped\n"; sleep 50; printf "/exit\n"; } \
  | fs_cli -H 127.0.0.1 -P 8021 -p "$(cat /run/freeswitch/esl_admin)" -n' >"$ev" 2>&1 &
listener=$!
sleep 3
$FAKE --profile test run --rm sipp tapcall || fail "scenario call placed"
# Mid-call: the tapped (inbound) leg and its tap status.
status=$($PODMAN exec $FS sh -c 'p=$(cat /run/freeswitch/esl_admin)
  for i in 1 2 3 4 5 6 7 8 9 10; do
    u=$(fs_cli -H 127.0.0.1 -P 8021 -p "$p" -x "show channels" | awk -F, "\$2==\"inbound\"{print \$1}" | head -n 1)
    [ -n "$u" ] && break; sleep 1
  done
  sleep 3; echo "$u"; fs_cli -H 127.0.0.1 -P 8021 -p "$p" -x "audio_tap $u status"')
uuid=$(echo "$status" | head -n 1)
[ -n "$uuid" ] || { echo "FAIL no tapped call found"; exit 1; }
echo "mid-call status of $uuid: $(echo "$status" | tail -n +2)"
echo "$status" | grep -q '"state":"connected"' && echo "$status" | grep -q '"frames_dropped":0' \
  && ! echo "$status" | grep -q '"frames_sent":0,' \
  && echo "ok   tap connected mid-call, sending, 0 frames dropped" || fail "tap connected mid-call, sending, 0 frames dropped"
sleep 25   # the call plays about 27 s of audio (20 s tones, then speech)
wait $listener
stopped=$(grep -o '{"reason"[^}]*}' "$ev")
echo "audio_tap::stopped: $stopped"
echo "$stopped" | grep -q '"reason":"hangup"' && echo "$stopped" | grep -q '"frames_dropped":0' \
  && echo "ok   module fired audio_tap::stopped (hangup, 0 dropped)" || fail "module fired audio_tap::stopped (hangup, 0 dropped)"
rm -f "$ev"
$PODMAN logs call-insights_rec-controller_1 2>&1 | grep "$uuid" | grep -q 'audio_tap::stopped' \
  && echo "ok   rec-controller got audio_tap::stopped" || fail "rec-controller got audio_tap::stopped"
$PODMAN logs call-insights_tap-receiver_1 2>&1 | grep "$uuid" | grep -q 'tap finalized complete=True' \
  && echo "ok   tap-receiver finalized the tap after stop" || fail "tap-receiver finalized the tap after stop"
$PODMAN exec $FS sh -c 'fs_cli -H 127.0.0.1 -P 8021 -p "$(cat /run/freeswitch/esl_admin)" -x "audio_tap stats"'

$RUN --network call-insights_internal -v call-insights_calls-data:/data:ro -v "$PWD/tests/e2e/fake:/fake:ro,Z" \
  --secret call_insights_ca_crt,target=/run/secrets/ca.crt --secret call_insights_ui_password,target=/run/secrets/ui_password \
  --user 10001:10001 $API_IMG python /fake/check.py verify "$uuid" /data || s=1

echo "fake model requests:"
$PODMAN logs call-insights_fake-models_1 2>/dev/null
log=$($PODMAN logs call-insights_fake-models_1 2>/dev/null)
echo "$log" | grep -q '"path": "/whisper/inference", "client": "insights-worker"' \
  && echo "$log" | grep -q '"path": "/ollama/api/chat", "client": "insights-worker"' \
  && echo "ok   transcription and chat went to the fake" || fail "transcription and chat went to the fake"
# The live per-turn path (VAD in tap-receiver) heard the speech and used the fake too.
echo "$log" | grep -q '"path": "/whisper/inference", "client": "tap-receiver"' \
  && echo "$log" | grep -q '"path": "/ollama/api/chat", "client": "tap-receiver"' \
  && echo "ok   live transcription and chat went to the fake" || fail "live transcription and chat went to the fake"
exit $s
