#!/bin/sh
set -eu

if [ "$(id -u)" = "0" ]; then
    mkdir -p /data
    chown -R appuser:appuser /data
    export HOME=/home/appuser
    exec setpriv --reuid="$(id -u appuser)" --regid="$(id -g appuser)" --init-groups "$@"
fi

exec "$@"
