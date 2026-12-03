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
SVCS="kamailio freeswitch esl-filter esl-proxy esl-proxy-runner rec-controller tap-receiver insights-worker api ui fake-models"
API_IMG=localhost/call-insights-api
s=0
fail() { echo "FAIL $1"; s=1; }
cleanup() {
  for c in $SVCS; do echo "call-insights_${c}_1"; done | xargs "$PODMAN" rm -f -t 2 >/dev/null
}

# The only guard against the Mac's Ollama/whisper: no service may name them.
if $FAKE config | awk '/^services:/{s=1;next} /^[^ ]/{s=0} s' | grep -Eq '9443|11434|8178|host\.containers\.internal'; then
  echo "FAIL a service still points at the host's model endpoints"; exit 1
fi
echo "ok   compose config: no service names host.containers.internal, 9443, 11434 or 8178"

$FAKE build freeswitch esl-filter rec-controller tap-receiver insights-worker api ui || exit 1
$FAKE up -d $SVCS || { cleanup; exit 1; }
trap cleanup EXIT
$RUN --user 10001:10001 -v call-insights_scenarios-build:/s -v "$PWD/tests/e2e/fake:/fake:ro,Z" \
  --network none $API_IMG python /fake/check.py tones /s/tapcheck || exit 1
sleep 25
$PODMAN exec $FS sh -c 'fs_cli -H 127.0.0.1 -P 8021 -p "$(cat /run/freeswitch/esl_admin)" -x "module_exists mod_audio_tap"' \
  | grep -q true && echo "ok   mod_audio_tap is loaded" || fail "mod_audio_tap is loaded"

$FAKE --profile test run --rm sipp tapcall || fail "scenario call placed"
sleep 5
# Mid-call: the tapped (inbound) leg and its tap status.
status=$($PODMAN exec $FS sh -c 'p=$(cat /run/freeswitch/esl_admin)
  u=$(fs_cli -H 127.0.0.1 -P 8021 -p "$p" -x "show channels" | awk -F, "\$2==\"inbound\"{print \$1}" | head -n 1)
  echo "$u"; fs_cli -H 127.0.0.1 -P 8021 -p "$p" -x "audio_tap $u status"')
uuid=$(echo "$status" | head -n 1)
echo "mid-call status of $uuid: $(echo "$status" | tail -n +2)"
echo "$status" | grep -q '"state":"streaming"' && echo "$status" | grep -q '"frames_dropped":0' \
  && echo "ok   tap streaming mid-call with 0 frames dropped" || fail "tap streaming mid-call with 0 frames dropped"
sleep 15   # the call is 10 s of audio

$PODMAN logs $FS 2>&1 | grep "audio_tap default stopped" | tail -n 1
$PODMAN logs $FS 2>&1 | grep -q "audio_tap default stopped: hangup" \
  && echo "ok   module stopped the tap on hangup" || fail "module stopped the tap on hangup"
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
exit $s
