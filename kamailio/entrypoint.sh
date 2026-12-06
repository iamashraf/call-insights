#!/bin/sh
set -eu
sh /usr/local/bin/provision.sh
exec kamailio -DD -E -f /etc/kamailio/kamailio.cfg
