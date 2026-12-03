#!/bin/sh
# Runs the app as PUID:PGID (default 99:100, Unraid's nobody:users) with
# UMASK (default 000, like Unraid's "New Permissions"), so the files it writes
# can be managed over SMB and by other containers. Started as a non-root user
# (docker --user), it runs as that user unchanged.
set -e

umask "${UMASK:-000}"

if [ "$(id -u)" = "0" ]; then
    PUID="${PUID:-99}"
    PGID="${PGID:-100}"
    # Hand over what earlier root runs (or a fresh volume) left behind; only
    # entries with another owner are touched, so this is quick after the first run.
    for dir in "${DOWNLOADS_DIR:-/downloads}" "${PLAYLISTS_DIR:-/playlists}" "${CONFIG_DIR:-/config}"; do
        mkdir -p "$dir"
        find "$dir" \( ! -user "$PUID" -o ! -group "$PGID" \) -exec chown -h "$PUID:$PGID" {} +
    done
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
fi

exec "$@"
