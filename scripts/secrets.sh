#!/bin/sh
set -eu
PODMAN=${PODMAN:-podman}
SIP_USERS=${SIP_USERS:-1001 2000}
rotate=0
[ "${1:-}" = --rotate ] && rotate=1

for u in $SIP_USERS; do
  printf '%s' "$u" | grep -Eqx '[0-9]{3,6}' || { echo "bad SIP user: $u" >&2; exit 1; }
done

for name in audio_tap_token esl_password_rec-controller esl_password_scenario-runner ui_password session_key $(for u in $SIP_USERS; do echo "sip_password_$u"; done); do
  if [ $rotate = 0 ] && $PODMAN secret inspect "call_insights_$name" >/dev/null 2>&1; then continue; fi
  LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 32 | $PODMAN secret create --replace "call_insights_$name" - >/dev/null
  echo "secret: $name created"
done
