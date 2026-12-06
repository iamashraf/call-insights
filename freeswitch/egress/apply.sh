#!/bin/sh
# Runs once in freeswitch-net's network namespace (shared by freeswitch and the ESL proxies).
# Rejects new connections to the podman host side (gvproxy 192.168.127.0/24, which forwards
# .254 to the Mac's loopback; pasta's 169.254.0.0/16; whatever host.containers.internal is).
# Replies to inbound traffic (published RTP ports) are established and pass.
# Then writes this namespace's id to $EGRESS_READY; freeswitch starts only when it matches.
set -eu
ready=${EGRESS_READY:-/run/egress/ready}
rm -f "$ready"

gw=$(getent ahostsv4 host.containers.internal | awk 'NR == 1 {print $1}')
dns=$(awk '$1 == "nameserver" && $2 ~ /^[0-9.]+$/ {printf "%s%s", s, $2; s = ", "}' /etc/resolv.conf)

{
  echo "table inet egress"
  echo "delete table inet egress"
  echo "table inet egress {"
  echo "  chain output {"
  echo "    type filter hook output priority filter; policy accept;"
  echo "    ct state established,related accept"
  [ -z "$dns" ] || echo "    ip daddr { $dns } meta l4proto { tcp, udp } th dport 53 accept"
  echo "    ip daddr { 192.168.127.0/24, 169.254.0.0/16 } reject"
  [ -z "$gw" ] || echo "    ip daddr $gw reject"
  echo "  }"
  echo "}"
} | nft -f -

nft list table inet egress
readlink /proc/self/ns/net > "$ready.tmp"
mv "$ready.tmp" "$ready"
echo "egress: host side blocked in $(cat "$ready") (host.containers.internal=${gw:-unresolved})"
