#!/bin/sh
# Checks that scripts/module-src.sh exports exactly the pinned mod_audio_tap commit.
# Runs on the Mac against a throwaway git repo (no containers).
set -u
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE # set inside git hooks; they would redirect every git below
fail=0
here=$(cd "$(dirname "$0")/../.." && pwd)
t=$(mktemp -d)
trap 'rm -rf "$t"' EXIT

ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; fail=1; }
g() { git -C "$t/clone" -c user.name=t -c user.email=t@example.invalid -c commit.gpgsign=false "$@"; }

git init -q "$t/clone"
mkdir "$t/clone/mk"
echo pinned > "$t/clone/mod.c"; echo rules > "$t/clone/mk/a.mk"
g add . && g commit -qm one
pin=$(g rev-parse HEAD)
g tag -am v1 v1; tagid=$(g rev-parse v1)
# The clone moves on and gets dirty; none of this may reach the export.
echo later > "$t/clone/later.c"; g add later.c && g commit -qm two
echo dirty > "$t/clone/mod.c"; echo junk > "$t/clone/untracked.c"
before=$(g status --porcelain; g rev-parse HEAD)

repo="$t/repo"; out="$repo/build/mod_audio_tap"
mkdir -p "$repo/scripts" "$repo/freeswitch"
cp "$here/scripts/module-src.sh" "$repo/scripts/"

# run <pin file content> [AUDIO_TAP_SRC]; sets rc and msg. Runs from / so no path depends on cwd.
run() {
  echo "$1" > "$repo/freeswitch/mod_audio_tap.commit"
  msg=$(cd / && AUDIO_TAP_SRC=${2-../clone} sh "$repo/scripts/module-src.sh" 2>&1); rc=$?
}

run "$pin"
[ $rc = 0 ] && ok "exports from a relative AUDIO_TAP_SRC" || bad "exports from a relative AUDIO_TAP_SRC: $msg"
[ "$(cd "$out" && find . -type f | sort | tr '\n' ' ')" = "./mk/a.mk ./mk/pinned-commit ./mod.c " ] \
  && ok "only the pinned commit's files" || bad "only the pinned commit's files"
[ "$(cat "$out/mod.c")" = pinned ] && ok "uncommitted edit stays out" || bad "uncommitted edit stays out"
[ "$(cat "$out/mk/pinned-commit")" = "$pin" ] && ok "records the commit id" || bad "records the commit id"
[ "$(g status --porcelain; g rev-parse HEAD)" = "$before" ] && ok "clone untouched" || bad "clone untouched"

echo stale > "$out/stale.c"
run "$pin" "$t/clone"
[ $rc = 0 ] && [ ! -e "$out/stale.c" ] && ok "absolute AUDIO_TAP_SRC; stale file removed" \
  || bad "absolute AUDIO_TAP_SRC; stale file removed"

# refused <name> <message part> <pin> [src]: fails, says why, and leaves no export behind.
refused() {
  name=$1 want=$2; shift 2
  run "$pin"; run "$@"
  [ $rc != 0 ] && echo "$msg" | grep -qF "$want" && [ ! -e "$out" ] && ok "$name" || bad "$name: rc=$rc $msg"
}
refused "missing clone" "no git clone at ../nowhere" "$pin" ../nowhere
refused "subdirectory of a clone" "no git clone at" "$pin" ../clone/mk
unknown=0123456789012345678901234567890123456789
refused "unknown commit" "$unknown is not a commit in" "$unknown"
refused "tag object id" "is not a commit in" "$tagid"
refused "short id" "40-character" "$(echo "$pin" | cut -c1-12)"
refused "branch name" "40-character" main
refused "unset" "40-character" unset
refused "empty pin" "40-character" ""
refused "two ids" "40-character" "$pin
$pin"

grep -qE '^[0-9a-f]{40}$' "$here/freeswitch/mod_audio_tap.commit" && ok "committed pin is a full id" \
  || bad "committed pin is a full id"
grep -qF 'audiotap: ./build/mod_audio_tap' "$here/compose.yaml" && ! grep -qF AUDIO_TAP_SRC "$here/compose.yaml" \
  && ok "compose builds only from the export" || bad "compose builds only from the export"
grep -qF 'cp mk/pinned-commit /out/usr/local/share/mod_audio_tap.commit' "$here/freeswitch/Containerfile" \
  && ok "image records the commit id" || bad "image records the commit id"

exit $fail
