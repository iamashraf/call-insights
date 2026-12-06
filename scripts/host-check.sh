#!/bin/sh
set -u
OLLAMA_MODEL=${OLLAMA_MODEL:-llama3.1:8b}
missing=0
ok() { echo "ok   $1"; }
miss() { echo "MISS $1"; missing=1; }
run() { "$@" 2>/dev/null; }

v=$(run podman --version | sed -n 's/.*version \([0-9]*\)\..*/\1/p')
if [ -n "$v" ] && [ "$v" -ge 5 ]; then ok "podman $v.x"; else miss "podman 5.x or newer"; fi

m=$(run podman machine inspect --format '{{.State}} {{.Resources.CPUs}} {{.Resources.Memory}}')
set -- $m
if [ "${1:-}" = running ]; then
  ok "podman machine running (${2:-?} CPUs, ${3:-?} MiB)"
  if [ "${2:-0}" -ge 6 ] && [ "${3:-0}" -ge 10240 ]; then ok "machine size"; else miss "machine size: need 6 CPUs and 10 GiB (podman machine set --cpus 6 --memory 10240)"; fi
else
  miss "podman machine not running (podman machine start)"
fi

listen() { run lsof -nP -iTCP:"$1" -sTCP:LISTEN | awk 'NR>1 {print $(NF-1)}' | sort -u; }
loopback_only() {
  a=$(listen "$1")
  [ -n "$a" ] && ! echo "$a" | grep -qvE "^(127\.0\.0\.1|\[::1\]):$1\$"
}
if loopback_only 11434; then ok "ollama bound to loopback only"
elif [ -z "$(listen 11434)" ]; then miss "ollama bound: nothing listens on 11434 (start Ollama)"
else miss "ollama bound beyond loopback ($(listen 11434 | tr '\n' ' ')); set OLLAMA_HOST=127.0.0.1"
fi
if run curl -fsS http://127.0.0.1:11434/api/tags | grep -q "\"name\":\"$OLLAMA_MODEL\""; then
  ok "ollama model $OLLAMA_MODEL"
else
  miss "ollama model $OLLAMA_MODEL (ollama pull $OLLAMA_MODEL)"
fi

if loopback_only 8178 && run ps -axo command | grep '[w]hisper-server' | grep -q 'large-v3'; then
  ok "whisper-server on loopback:8178 with a large-v3 model"
else
  miss "whisper-server on 127.0.0.1:8178 with a large-v3(-turbo) model (whisper.cpp built with Metal)"
fi

if run nginx -v >/dev/null; then ok "nginx (host TLS proxy)"; else miss "nginx (brew install nginx)"; fi

case "$(run fdesetup status)" in
  *"is On"*) ok "FileVault on";;
  *) miss "FileVault is not on (recordings sit on this disk)";;
esac

if run python3.12 --version >/dev/null; then ok "python 3.12"; else miss "python 3.12"; fi
if run uv --version >/dev/null; then ok "uv"; else miss "uv"; fi
nv=$(run node --version | sed -n 's/^v\([0-9]*\)\..*/\1/p')
if [ -n "$nv" ] && [ "$nv" -ge 24 ]; then ok "node $nv"; else miss "node 24 or newer"; fi

echo "note only host-relay can reach this Mac's loopback, and it forwards to the host proxy (9443) only."
echo "     podman forwards host.containers.internal to 127.0.0.1 here, so binding to loopback alone keeps"
echo "     no container out. tap-receiver and insights-worker are internal-only; freeswitch rejects new"
echo "     connections to the podman host side. With the stack up, check it: make check-loopback"

exit $missing
