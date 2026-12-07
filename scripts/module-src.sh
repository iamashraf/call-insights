#!/bin/sh
# Exports the pinned mod_audio_tap commit (freeswitch/mod_audio_tap.commit) into build/mod_audio_tap,
# the only module source the build reads. It comes from a local clone: AUDIO_TAP_SRC, relative to
# the repo root. git archive takes committed files only.
set -eu
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE
export GIT_NO_REPLACE_OBJECTS=1 # a local replace ref must not swap the pinned content
cd "$(dirname "$0")/.."
pin=freeswitch/mod_audio_tap.commit
src=${AUDIO_TAP_SRC:-../mod_audio_tap}
out=build/mod_audio_tap
die() { echo "module-src: $1" >&2; exit 1; }

rm -rf "$out" # a failed run must not leave an older export to be built
ref=$(cat "$pin")
case $ref in *[!0-9a-f]*) ref= ;; esac
[ ${#ref} = 40 ] || die "$pin must hold one full 40-character commit id"
# .git test: git run in a subdirectory would archive only that subdirectory.
[ -e "$src/.git" ] || die "no git clone at $src (clone mod_audio_tap there as docs/SETUP.md says, or set AUDIO_TAP_SRC)"
[ "$(git -C "$src" cat-file -t "$ref" 2>/dev/null)" = commit ] \
  || die "$ref is not a commit in $src (fetch it there)"

mkdir -p build
tmp=$(mktemp -d build/module-src.XXXXXX)
trap 'rm -rf "$tmp"' EXIT
# To a file, not a pipe: sh would hide a failed archive.
git -C "$src" archive "$ref" >"$tmp/src.tar"
mkdir -p "$tmp/src/mk"
tar -xf "$tmp/src.tar" -C "$tmp/src"
# Under mk/ because the module's allow-list .containerignore keeps that folder.
echo "$ref" >"$tmp/src/mk/pinned-commit"
mv "$tmp/src" "$out"
echo "module-src: mod_audio_tap $ref"
