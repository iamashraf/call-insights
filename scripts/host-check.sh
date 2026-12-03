#!/bin/sh
# Reports which Mac prerequisites are present. It never installs or changes anything.
# Exit 0 when everything is present, 1 otherwise.
set -u
OLLAMA_MODEL=${OLLAMA_MODEL:-qwen2.5:7b}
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

# Addresses listening on a TCP port, one per line (lsof prints a header first).
listen() { run lsof -nP -iTCP:"$1" -sTCP:LISTEN | awk 'NR>1 {print $(NF-1)}' | sort -u; }
# True when something listens on the port and every socket is loopback-only.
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

if run caddy version >/dev/null; then ok "caddy (host TLS proxy)"; else miss "caddy (brew install caddy)"; fi

case "$(run fdesetup status)" in
  *"is On"*) ok "FileVault on";;
  *) miss "FileVault is not on (recordings sit on this disk)";;
esac

if run python3.12 --version >/dev/null; then ok "python 3.12"; else miss "python 3.12"; fi
if run uv --version >/dev/null; then ok "uv"; else miss "uv"; fi
# ui/package.json needs Node 24 or newer.
nv=$(run node --version | sed -n 's/^v\([0-9]*\)\..*/\1/p')
if [ -n "$nv" ] && [ "$nv" -ge 24 ]; then ok "node $nv"; else miss "node 24 or newer"; fi

# Not a check: a limit of the design that binding to 127.0.0.1 does not remove.
echo "note edge-network containers can reach Ollama (11434) and whisper-server (8178) directly:"
echo "     podman forwards host.containers.internal to this Mac's loopback, so binding to 127.0.0.1"
echo "     does not keep kamailio, freeswitch, ui, tap-receiver or insights-worker out; only the"
echo "     internal-only services (api, rec-controller, scenario-runner) cannot reach them."

exit $missing
