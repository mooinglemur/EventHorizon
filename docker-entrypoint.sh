#!/bin/sh
# Fix ownership of the /data bind mount, then drop to the unprivileged user.
#
# A bind mount keeps the *host* directory's ownership, masking the image's chowned /data. So when
# ./data on the host is owned by root (or your host user), the in-container uid 10001 can't write
# fernet.key. We run this entrypoint as root only to chown the mount, then exec as `eventhorizon`
# via gosu - the process itself never runs as root.
set -e

DATA_DIR="${EVENTHORIZON_DATA_DIR:-/data}"

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$DATA_DIR"
    chown -R eventhorizon:eventhorizon "$DATA_DIR"
    exec gosu eventhorizon "$@"
fi

# Already unprivileged (e.g. compose `user:` override) - run as-is.
exec "$@"
