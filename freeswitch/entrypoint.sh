#!/bin/sh
set -eu
SECRETS_DIR=${SECRETS_DIR:-/run/secrets}
RUN_DIR=${RUN_DIR:-/run/freeswitch}
RECORDINGS_DIR=${RECORDINGS_DIR:-/recordings}
FREESWITCH=${FREESWITCH:-freeswitch}

printf '%s' "${HOST_LAN_IP:-}" | grep -Eqx '([0-9]{1,3}\.){3}[0-9]{1,3}' \
  || { echo "entrypoint: HOST_LAN_IP must be an IPv4 address" >&2; exit 1; }
printf '%s' "${FS_SIP_IP:-}" | grep -Eqx '([0-9]{1,3}\.){3}[0-9]{1,3}' \
  || { echo "entrypoint: FS_SIP_IP must be an IPv4 address" >&2; exit 1; }
for f in tls.key tls.crt ca.crt; do
  [ -s "$SECRETS_DIR/$f" ] || { echo "entrypoint: missing secret $f" >&2; exit 1; }
done

# freeswitch-egress writes this namespace's id once the host side is blocked; fail closed without it.
EGRESS_READY=${EGRESS_READY:-/run/egress/ready}
netns=$(readlink /proc/self/ns/net)
i=0
until [ "$(cat "$EGRESS_READY" 2>/dev/null)" = "$netns" ]; do
  [ "$i" -lt "${EGRESS_WAIT:-60}" ] || { echo "entrypoint: host side not blocked in $netns ($EGRESS_READY)" >&2; exit 1; }
  i=$((i + 1)); sleep 1
done

umask 077
mkdir -p "$RUN_DIR/tls" "$RUN_DIR/log" "$RUN_DIR/db" "$RUN_DIR/storage" "$RUN_DIR/cache"
cat "$SECRETS_DIR/tls.key" "$SECRETS_DIR/tls.crt" > "$RUN_DIR/tls/agent.pem"
cat "$SECRETS_DIR/ca.crt" > "$RUN_DIR/tls/cafile.pem"
LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 32 > "$RUN_DIR/esl_admin"

chmod 2770 "$RECORDINGS_DIR"
umask 007

exec "$FREESWITCH" -nonat -nort -np -nf -c \
  -conf /etc/freeswitch -mod /usr/local/freeswitch/mod -sounds /sounds \
  -log "$RUN_DIR/log" -db "$RUN_DIR/db" -run "$RUN_DIR" -storage "$RUN_DIR/storage" \
  -cache "$RUN_DIR/cache" -certs "$RUN_DIR/tls" -temp /tmp -recordings "$RECORDINGS_DIR"
