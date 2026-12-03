#!/bin/sh
# Starts the ui nginx. It looks up "api" through the container's DNS server at run time
# (nginx does not read /etc/resolv.conf itself), so a recreated api with a new IP is found.
set -eu
ns=$(awk '$1 == "nameserver" {print $2; exit}' /etc/resolv.conf)
case $ns in *:*) ns="[$ns]";; esac
echo "resolver $ns valid=10s;" > /tmp/resolver.conf
exec nginx -g 'daemon off;'
