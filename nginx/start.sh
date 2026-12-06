#!/bin/sh
set -eu
ns=$(awk '$1 == "nameserver" {print $2; exit}' /etc/resolv.conf)
case $ns in *:*) ns="[$ns]";; esac
echo "resolver $ns valid=10s;" > /tmp/resolver.conf
exec nginx -g 'daemon off;'
