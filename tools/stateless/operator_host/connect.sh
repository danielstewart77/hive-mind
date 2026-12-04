#!/bin/sh
set -eu
credentials=/run/hive-operator
if [ ! -r "$credentials/identity" ] || [ ! -r "$credentials/known_hosts" ]; then
    printf '%s\n' 'Operator host credentials are not attached. Ask a Hive administrator to grant host access.' >&2
    exit 1
fi
exec ssh -F /dev/null -o BatchMode=yes -o IdentitiesOnly=yes \
    -o StrictHostKeyChecking=yes -o HostKeyAlias=hive-operator \
    -o GlobalKnownHostsFile=/dev/null -o "UserKnownHostsFile=$credentials/known_hosts" \
    -o ConnectTimeout=10 -i "$credentials/identity" hive-operator@host.docker.internal "$@"
