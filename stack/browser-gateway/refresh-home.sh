#!/bin/sh
# browser-gateway's health check: makes Squid read squid.conf again when the
# home site's public address has changed, since Squid looks that address up
# only when it reads the file.
seen=/tmp/home-address
now="$(getent ahosts jaraberrocal.readmyblog.org | cut -d' ' -f1 | sort -u)"
# No answer: keep the address Squid has.
if [ -n "$now" ] && [ "$now" != "$(cat "$seen" 2>/dev/null)" ]; then
  squid -k reconfigure && echo "$now" > "$seen"
fi
