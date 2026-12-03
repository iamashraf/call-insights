#!/bin/sh
# Builds the subscriber DB and listen file from secrets and env, then runs Kamailio in the foreground.
set -eu
sh /usr/local/bin/provision.sh
exec kamailio -DD -E -f /etc/kamailio/kamailio.cfg
