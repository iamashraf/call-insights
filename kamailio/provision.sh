#!/bin/sh
set -eu
SECRETS_DIR=${SECRETS_DIR:-/run/secrets}
RUN_DIR=${RUN_DIR:-/run/kamailio}
REALM=call-insights
SCHEMA=/usr/share/kamailio/db_sqlite

printf '%s' "${HOST_LAN_IP:-}" | grep -Eqx '([0-9]{1,3}\.){3}[0-9]{1,3}' \
  || { echo "provision: HOST_LAN_IP must be an IPv4 address" >&2; exit 1; }

umask 077
mkdir -p "$RUN_DIR"
tmp="$RUN_DIR/kamailio.sqlite.tmp"
rm -f "$tmp"
sqlite3 "$tmp" < "$SCHEMA/standard-create.sql"
sqlite3 "$tmp" < "$SCHEMA/auth_db-create.sql"

n=0
for f in "$SECRETS_DIR"/sip_password_*; do
  [ -e "$f" ] || continue
  user=${f##*/sip_password_}
  printf '%s' "$user" | grep -Eqx '[0-9]{3,6}' || { echo "provision: bad SIP user name in $f" >&2; rm -f "$tmp"; exit 1; }
  pw=$(cat "$f")
  [ -n "$pw" ] || { echo "provision: empty password for $user" >&2; rm -f "$tmp"; exit 1; }
  ha1=$(printf '%s' "$user:$REALM:$pw" | md5sum | cut -d' ' -f1)
  ha1b=$(printf '%s' "$user@$REALM:$REALM:$pw" | md5sum | cut -d' ' -f1)
  sqlite3 "$tmp" "insert into subscriber (username, domain, ha1, ha1b) values ('$user', '', '$ha1', '$ha1b');"
  n=$((n + 1))
done
[ $n -gt 0 ] || { echo "provision: no sip_password_<user> secrets found" >&2; rm -f "$tmp"; exit 1; }
mv -f "$tmp" "$RUN_DIR/kamailio.sqlite"

cat > "$RUN_DIR/listen.cfg" <<EOF
listen=tls:0.0.0.0:5061 advertise $HOST_LAN_IP:5061 name "public"
listen=tls:0.0.0.0:5062 advertise kamailio:5062 name "internal"
alias=$HOST_LAN_IP:5061
EOF
echo "provision: $n SIP users"
