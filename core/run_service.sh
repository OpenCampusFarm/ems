#!/bin/sh
set -eu
cd /home/pi/ems

case "$1" in
    ems) module=core.main ;;
    fan) module=core.devices.fan_control ;;
    *) exit 2 ;;
esac

# Keep the shared environment owned by pi and give root-created sidecars the pi group.
runuser -u pi -- uv sync --project core --inexact
python=/home/pi/ems/core/.venv/bin/python
if [ "$1" = ems ]; then
    runuser -u pi -- "$python" -B -m core.database.runtime_storage
fi
exec setpriv --regid pi --clear-groups "$python" -B -u -m "$module"
