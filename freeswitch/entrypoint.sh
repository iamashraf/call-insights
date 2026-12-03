#!/bin/sh
# Prepares FreeSWITCH's runtime files from the mounted secrets, then runs it in the foreground.
# Every writable path is a tmpfs or a volume; the image itself stays read-only.
set -eu
SECRETS_DIR=${SECRETS_DIR:-/run/secrets}
RUN_DIR=${RUN_DIR:-/run/freeswitch}
RECORDINGS_DIR=${RECORDINGS_DIR:-/recordings}
FREESWITCH=${FREESWITCH:-freeswitch}

# HOST_LAN_IP lands in SDP (ext-rtp-ip) through env-set, so it must be a plain IPv4 address.
printf '%s' "${HOST_LAN_IP:-}" | grep -Eqx '([0-9]{1,3}\.){3}[0-9]{1,3}' \
  || { echo "entrypoint: HOST_LAN_IP must be an IPv4 address" >&2; exit 1; }
# SIP binds to the internal-network address (compose pins it) so Kamailio always reaches it.
printf '%s' "${FS_SIP_IP:-}" | grep -Eqx '([0-9]{1,3}\.){3}[0-9]{1,3}' \
  || { echo "entrypoint: FS_SIP_IP must be an IPv4 address" >&2; exit 1; }
# Without these, sofia would generate a self-signed cert instead of failing.
for f in tls.key tls.crt ca.crt; do
  [ -s "$SECRETS_DIR/$f" ] || { echo "entrypoint: missing secret $f" >&2; exit 1; }
done

umask 077
mkdir -p "$RUN_DIR/tls" "$RUN_DIR/log" "$RUN_DIR/db" "$RUN_DIR/storage" "$RUN_DIR/cache"
cat "$SECRETS_DIR/tls.key" "$SECRETS_DIR/tls.crt" > "$RUN_DIR/tls/agent.pem"
cat "$SECRETS_DIR/ca.crt" > "$RUN_DIR/tls/cafile.pem"
# ESL's global password changes on every start and is used only by fs_cli inside this
# container. Clients log in as ESL users with allow-lists (conf/directory/esl.xml).
LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 32 > "$RUN_DIR/esl_admin"

# Recordings are shared with the Python services (group 10001): group rw, new files keep the group.
chmod 2770 "$RECORDINGS_DIR"
umask 007

exec "$FREESWITCH" -nonat -nort -np -nf -c \
  -conf /etc/freeswitch -mod /usr/local/freeswitch/mod -sounds /sounds \
  -log "$RUN_DIR/log" -db "$RUN_DIR/db" -run "$RUN_DIR" -storage "$RUN_DIR/storage" \
  -cache "$RUN_DIR/cache" -certs "$RUN_DIR/tls" -temp /tmp -recordings "$RECORDINGS_DIR"
