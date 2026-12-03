#!/bin/sh
# Renders the IVR prompts with Piper (in a container) into freeswitch/sounds/ivr/.
# The WAVs are build output (gitignored); the FreeSWITCH image copies them in.
set -eu
cd "$(dirname "$0")/.."
PODMAN=${PODMAN:-podman}
IMG=localhost/call-insights-piper
OUT=freeswitch/sounds/ivr
$PODMAN build -q -t $IMG scripts/piper >/dev/null
mkdir -p $OUT

render() {
  printf '%s\n' "$2" | $PODMAN run --rm -i --network none --cap-drop ALL --read-only --tmpfs /tmp \
    -e HOME=/tmp $IMG 2>/dev/null > "$OUT/$1.wav.tmp"
  # A WAV starts with RIFF; anything else means Piper failed.
  [ "$(head -c 4 "$OUT/$1.wav.tmp")" = RIFF ] || { echo "piper failed for $1" >&2; exit 1; }
  mv "$OUT/$1.wav.tmp" "$OUT/$1.wav"
  echo "prompt: $OUT/$1.wav"
}
render greeting "Thank you for calling Acme Telecom."
render reason "Please tell me briefly why you are calling."
render connecting "Connecting you to an agent."
render no_agents "No agents are available right now. Goodbye."
