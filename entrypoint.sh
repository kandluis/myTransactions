#!/bin/sh
set -eu

if [ "$(id -u)" = "0" ]; then
    mkdir -p /data
    if [ "$(stat -c '%U:%G' /data)" != "appuser:appuser" ]; then
        chown -R appuser:appuser /data
    fi
    export HOME=/home/appuser
    exec setpriv --reuid="$(id -u appuser)" --regid="$(id -g appuser)" --init-groups "$@"
fi

exec "$@"
