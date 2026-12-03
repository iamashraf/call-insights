#!/bin/sh
# Checks scripts/host-check.sh with stub commands on PATH. Runs on the Mac (no containers).
set -u
fail=0
here=$(cd "$(dirname "$0")/../.." && pwd)
t=$(mktemp -d)
trap 'rm -rf "$t"' EXIT

ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; fail=1; }
stub() { printf '#!/bin/sh\n%s\n' "$2" > "$t/$1/$3"; chmod +x "$t/$1/$3"; }

# "good": every prerequisite present and configured
mkdir -p "$t/good" "$t/bad"
stub good 'case "$*" in
  "--version") echo "podman version 5.4.0";;
  "machine inspect"*) echo "running 8 12288";;
esac' podman
stub good 'echo "FileVault is On."' fdesetup
# Real lsof prints a header line and one line per socket (IPv4 and IPv6).
stub good 'echo "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME"
case "$*" in *11434*) echo "ollama 1 u 3u IPv4 0x1 0t0 TCP 127.0.0.1:11434 (LISTEN)"; echo "ollama 1 u 4u IPv6 0x2 0t0 TCP [::1]:11434 (LISTEN)";; *8178*) echo "whisper 2 u 3u IPv4 0x3 0t0 TCP 127.0.0.1:8178 (LISTEN)";; esac' lsof
stub good 'echo "{\"models\":[{\"name\":\"qwen2.5:7b\"}]}"' curl
stub good 'echo "whisper-server -m /m/ggml-large-v3-turbo.bin --host 127.0.0.1 --port 8178"' ps
stub good 'echo nginx version: nginx/1.31.10' nginx
stub good 'echo "Python 3.12.8"' python3.12
stub good 'echo "uv 0.9.0"' uv
stub good 'echo v24.11.0' node

# "bad": tools missing, ollama on all interfaces, FileVault off, small machine, old node
stub bad 'case "$*" in
  "--version") echo "podman version 5.4.0";;
  "machine inspect"*) echo "running 2 4096";;
esac' podman
stub bad 'echo "FileVault is Off."' fdesetup
stub bad 'echo "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME"
case "$*" in *11434*) echo "ollama 1 u 3u IPv4 0x1 0t0 TCP 127.0.0.1:11434 (LISTEN)"; echo "ollama 1 u 4u IPv4 0x2 0t0 TCP *:11434 (LISTEN)";; esac' lsof
stub bad 'echo "{\"models\":[]}"' curl
stub bad 'true' ps
stub bad 'echo v20.1.0' node
for c in nginx python3.12 uv; do stub bad 'exit 127' "$c"; done

out=$(PATH="$t/good:/usr/bin:/bin" OLLAMA_MODEL=qwen2.5:7b sh "$here/scripts/host-check.sh" 2>&1); rc=$?
[ $rc = 0 ] && ok "all present: exit 0" || { bad "all present: exit 0 (got $rc)"; echo "$out"; }
echo "$out" | grep -q '^MISS' && bad "all present: no MISS lines" || ok "all present: no MISS lines"

out=$(PATH="$t/bad:/usr/bin:/bin" OLLAMA_MODEL=qwen2.5:7b sh "$here/scripts/host-check.sh" 2>&1); rc=$?
[ $rc = 1 ] && ok "missing: exit 1" || bad "missing: exit 1 (got $rc)"
for what in nginx uv python node filevault "ollama bound" "ollama model" whisper "machine size"; do
  echo "$out" | grep -i '^MISS' | grep -qi "$what" && ok "missing: reports $what" || { bad "missing: reports $what"; }
done
echo "$out" | grep -q '^note .*11434.*8178' && ok "states that edge containers can reach Ollama/whisper directly" || bad "states that edge containers can reach Ollama/whisper directly"
[ $fail = 0 ] || echo "$out"
exit $fail
