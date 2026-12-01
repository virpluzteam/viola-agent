#!/bin/sh
# Make sure the data directory exists and is writable before starting viola.
dir="${VIOLA_DATA_DIR:-$HOME/.viola}"
mkdir -p "$dir" 2>/dev/null
if [ ! -w "$dir" ]; then
    owner_uid=$(stat -c %u "$dir" 2>/dev/null || stat -f %u "$dir" 2>/dev/null)
    cat >&2 <<EOF
Error: $dir is not writable (owned by UID $owner_uid, running as UID $(id -u)).

Fix (pick one):
  Host:   sudo chown -R 1000:1000 <the host folder mounted at $dir, e.g. ./data>
  Docker: docker run --user \$(id -u):\$(id -g) ...
  Podman: podman run --userns=keep-id ...
EOF
    exit 1
fi
exec viola "$@"
