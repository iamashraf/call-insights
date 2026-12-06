#!/bin/sh
# Checks that pki/dev-ca.sh never silently replaces the CA other checkouts share.
# Runs on the Mac with a stub podman, on a copy of pki/ in a temp dir (no containers).
set -u
fail=0
here=$(cd "$(dirname "$0")/../.." && pwd)
t=$(mktemp -d)
trap 'rm -rf "$t"' EXIT

ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; fail=1; }

mkdir "$t/bin"
cat > "$t/bin/podman" <<'STUB'
#!/bin/sh
echo "$*" >> "$LOG"
case "$1 $2" in
  "secret ls") [ -z "${LS_FAILS:-}" ] || exit 125
               [ -z "${HAS_CA:-}" ] || echo call_insights_ca_crt;;
  "secret inspect") [ -n "${HAS_CA:-}" ] || exit 1;;
  "run --rm") # stands in for issue.sh: drop dummy files into the /w mount
    for a in "$@"; do case "$a" in *:/w) w=${a%:/w};; esac; done
    for f in ca host-proxy; do : > "$w/$f.crt"; : > "$w/$f.key"; done;;
esac
STUB
chmod +x "$t/bin/podman"

# run <case> <HAS_CA> <PKI_NEW_CA> <LS_FAILS> [args]; sets rc, out, repo, log
run() {
  repo="$t/$1"; log="$t/$1.log"; mkdir -p "$repo/pki"; : > "$log"
  cp "$here/pki/dev-ca.sh" "$repo/pki/"
  has=$2 new=$3 lsf=$4; shift 4
  out=$(PATH="$t/bin:/usr/bin:/bin" PODMAN="$t/bin/podman" LOG="$log" HAS_CA="$has" PKI_NEW_CA="$new" \
    LS_FAILS="$lsf" HOST_LAN_IP=192.0.2.1 sh "$repo/pki/dev-ca.sh" "$@" 2>&1); rc=$?
}
untouched() { [ $rc != 0 ] && ! grep -Eqv '^secret (ls|inspect)' "$log" && [ ! -e "$repo/secrets" ]; }

run fresh 1 "" ""
untouched && ok "shared CA, no ca.key: stops and changes nothing" || bad "shared CA, no ca.key: stops and changes nothing"
for what in ca.key 'secrets/' 'PKI_NEW_CA=1'; do
  echo "$out" | grep -qF "$what" && ok "message mentions $what" || bad "message mentions $what"
done

run rotate 1 "" "" --rotate
untouched && ok "--rotate does not bypass the guard" || bad "--rotate does not bypass the guard"

run lsfail 1 "" 1
untouched && ok "podman cannot list secrets: stops" || bad "podman cannot list secrets: stops"

run forced 1 1 ""
[ $rc = 0 ] && grep -q '^secret create --replace call_insights_ca_crt ' "$log" \
  && ok "PKI_NEW_CA=1 replaces the CA" || bad "PKI_NEW_CA=1 replaces the CA"

run clean "" "" ""
[ $rc = 0 ] && grep -q '^secret create --replace call_insights_ca_crt ' "$log" && [ -f "$repo/secrets/pki/ca.key" ] \
  && ok "no shared CA: mints one as before" || bad "no shared CA: mints one as before"

echo k > "$repo/secrets/pki/ca.key"; : > "$log"
out=$(PATH="$t/bin:/usr/bin:/bin" PODMAN="$t/bin/podman" LOG="$log" HAS_CA=1 PKI_NEW_CA="" HOST_LAN_IP=192.0.2.1 \
  sh "$repo/pki/dev-ca.sh" 2>&1); rc=$?
[ $rc = 0 ] && ! grep -q '^secret create' "$log" && ok "ca.key present: runs as before" || bad "ca.key present: runs as before"

# Legacy CA (no name constraints): never replaced without PKI_NEW_CA=1.
legacy() { # case: a repo with an unconstrained, valid CA
  repo="$t/$1"; log="$t/$1.log"; mkdir -p "$repo/pki" "$repo/secrets/pki"; : > "$log"
  cp "$here/pki/dev-ca.sh" "$repo/pki/"
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3650 -subj /CN=old \
    -keyout "$repo/secrets/pki/ca.key" -out "$repo/secrets/pki/ca.crt" 2>/dev/null
  fp=$(openssl x509 -in "$repo/secrets/pki/ca.crt" -noout -fingerprint)
}
runl() { out=$(PATH="$t/bin:/usr/bin:/bin" PODMAN="$t/bin/podman" LOG="$log" HAS_CA=1 PKI_NEW_CA="$1" \
  HOST_LAN_IP=192.168.1.2 sh "$repo/pki/dev-ca.sh" $2 2>&1); rc=$?; }
kept() { [ "$(openssl x509 -in "$repo/secrets/pki/ca.crt" -noout -fingerprint)" = "$fp" ]; }

legacy old1; runl "" --rotate
[ $rc != 0 ] && kept && ! grep -q '^run ' "$log" && echo "$out" | grep -q 'no name constraints' && echo "$out" | grep -qF 'PKI_NEW_CA=1' \
  && ok "legacy CA, --rotate: clear message, CA kept" || bad "legacy CA, --rotate: clear message, CA kept"
legacy old2; runl "" ""
[ $rc = 0 ] && kept && echo "$out" | grep -q 'warning.*no name constraints' \
  && ok "legacy CA, plain run: warns and keeps working" || bad "legacy CA, plain run: warns and keeps working"
legacy old3; runl 1 --rotate
[ $rc = 0 ] && ! kept && ok "legacy CA, PKI_NEW_CA=1 --rotate: replaced on purpose" || bad "legacy CA, PKI_NEW_CA=1 --rotate: replaced on purpose"

exit $fail
