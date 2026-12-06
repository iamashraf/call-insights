#!/bin/sh
set -u
fail=0
ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; fail=1; }
check() { if eval "$2" >/dev/null 2>&1; then ok "$1"; else bad "$1"; fi; }

here=$(cd "$(dirname "$0")/../.." && pwd)
t=$(mktemp -d)
export SECRETS_DIR="$t/secrets" RUN_DIR="$t/run" RECORDINGS_DIR="$t/rec" HOST_LAN_IP=192.0.2.10 FS_SIP_IP=172.31.250.10
export FREESWITCH="$t/fake-freeswitch" EGRESS_READY="$t/egress-ready" EGRESS_WAIT=0
readlink /proc/self/ns/net > "$EGRESS_READY"
printf '#!/bin/sh\necho "$@" > "%s/args"\n' "$t" > "$FREESWITCH"; chmod +x "$FREESWITCH"
mkdir -p "$SECRETS_DIR" "$RECORDINGS_DIR"
printf 'KEY\n' > "$SECRETS_DIR/tls.key"; printf 'CERT\n' > "$SECRETS_DIR/tls.crt"; printf 'CA\n' > "$SECRETS_DIR/ca.crt"

check "starts" "sh $here/freeswitch/entrypoint.sh"
check "agent.pem is key then cert" "[ \"\$(cat $RUN_DIR/tls/agent.pem)\" = \"\$(printf 'KEY\nCERT')\" ]"
check "cafile.pem is the CA" "[ \"\$(cat $RUN_DIR/tls/cafile.pem)\" = CA ]"
check "ESL admin password: random, 32 chars, private" "[ \"\$(tr -d '\n' < $RUN_DIR/esl_admin | wc -c)\" = 32 ] && [ \"\$(stat -c %a $RUN_DIR/esl_admin)\" = 600 ]"
check "agent.pem is private" "[ \"\$(stat -c %a $RUN_DIR/tls/agent.pem)\" = 600 ]"
check "recordings dir is group rw + setgid" "[ \"\$(stat -c %a $RECORDINGS_DIR)\" = 2770 ]"
check "runs with the container paths" "grep -q -- '-conf /etc/freeswitch' $t/args && grep -q -- '-recordings $RECORDINGS_DIR' $t/args && grep -q -- '-log $RUN_DIR/log' $t/args"
check "no realtime, nat probing or priority change" "grep -q -- '-nonat' $t/args && grep -q -- '-nort' $t/args && grep -q -- '-np' $t/args"

rm -f "$t/args"
check "refuses bad HOST_LAN_IP" "! HOST_LAN_IP='1.2.3.4\"/><x' sh $here/freeswitch/entrypoint.sh"
check "freeswitch not started after refusal" "[ ! -e $t/args ]"
check "refuses a missing FS_SIP_IP" "! FS_SIP_IP= sh $here/freeswitch/entrypoint.sh"
check "refuses a bad FS_SIP_IP" "! FS_SIP_IP='1.2.3.4 x' sh $here/freeswitch/entrypoint.sh"
check "refuses without the egress marker" "! EGRESS_READY=$t/none sh $here/freeswitch/entrypoint.sh"
echo 'net:[1]' > "$t/other"
check "refuses a marker from another network namespace" "! EGRESS_READY=$t/other sh $here/freeswitch/entrypoint.sh"
check "freeswitch not started without the egress block" "[ ! -e $t/args ]"
rm "$SECRETS_DIR/ca.crt"
check "refuses missing CA (sofia would self-sign)" "! sh $here/freeswitch/entrypoint.sh"
printf 'CA\n' > "$SECRETS_DIR/ca.crt"; : > "$SECRETS_DIR/tls.key"
check "refuses empty key" "! sh $here/freeswitch/entrypoint.sh"

rm -rf "$t"
exit $fail
