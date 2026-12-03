#!/bin/sh
# Checks kamailio/provision.sh. Runs inside the kamailio image:
#   sh tests/e2e/test_kamailio_provision.sh
set -u
fail=0
ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; fail=1; }
check() { if eval "$2" >/dev/null 2>&1; then ok "$1"; else bad "$1"; fi; }

here=$(cd "$(dirname "$0")/../.." && pwd)
t=$(mktemp -d)
export SECRETS_DIR="$t/secrets" RUN_DIR="$t/run" HOST_LAN_IP=192.0.2.10
mkdir -p "$SECRETS_DIR"
printf 's3cret' > "$SECRETS_DIR/sip_password_1001"
printf 'other' > "$SECRETS_DIR/sip_password_2000"
printf 'x' > "$SECRETS_DIR/tls.key"   # unrelated secrets are ignored

check "provision succeeds" "sh $here/kamailio/provision.sh"
db="$RUN_DIR/kamailio.sqlite"
q() { sqlite3 "$db" "$1"; }
# Vectors: md5("1001:call-insights:s3cret"), md5("1001@call-insights:call-insights:s3cret")
check "ha1 for 1001" "[ \"\$(q \"select ha1 from subscriber where username='1001'\")\" = d7016639430caeec672973a50443d70d ]"
check "ha1b for 1001" "[ \"\$(q \"select ha1b from subscriber where username='1001'\")\" = 9a5a98dc15a1e45a2ce84f0e4d3013ea ]"
check "two users" "[ \"\$(q 'select count(*) from subscriber')\" = 2 ]"
check "no plaintext password stored" "! grep -a -q s3cret $db"
check "version table filled" "[ \"\$(q \"select table_version from version where table_name='subscriber'\")\" -ge 1 ]"
check "listen file advertises LAN IP" "grep -q 'advertise 192.0.2.10:5061' $RUN_DIR/listen.cfg"
check "LAN IP is an alias on 5061 only (softphone Contacts use other ports)" "grep -qx 'alias=192.0.2.10:5061' $RUN_DIR/listen.cfg"
check "internal socket advertises the cert name" "grep -q '5062 advertise kamailio:5062' $RUN_DIR/listen.cfg"
check "rerun replaces cleanly" "sh $here/kamailio/provision.sh && [ \"\$(q 'select count(*) from subscriber')\" = 2 ]"

printf 'x' > "$SECRETS_DIR/sip_password_1001'--"
check "rejects bad user name" "! sh $here/kamailio/provision.sh"
rm -f "$SECRETS_DIR/sip_password_1001'--"

printf '' > "$SECRETS_DIR/sip_password_3000"
check "rejects empty password" "! sh $here/kamailio/provision.sh"
rm -f "$SECRETS_DIR/sip_password_3000"

check "rejects bad HOST_LAN_IP" "! HOST_LAN_IP='1.2.3.4 ; x' sh $here/kamailio/provision.sh"
check "rejects missing HOST_LAN_IP" "! HOST_LAN_IP= sh $here/kamailio/provision.sh"

rm -rf "$SECRETS_DIR"; mkdir -p "$SECRETS_DIR"
check "rejects no users" "! sh $here/kamailio/provision.sh"

rm -rf "$t"
exit $fail
