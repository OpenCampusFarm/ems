#!/bin/sh
set -eu

cd "$(dirname "$0")"
python="$PWD/.venv/bin/python"
uv=$(command -v uv || printf '%s\n' /home/pi/.local/bin/uv)

set -- "$uv" sync --inexact
if "$python" -B -c 'from importlib.util import find_spec; raise SystemExit(find_spec("RPi.GPIO") is None)' 2>/dev/null; then
    # Keep the installed native driver with its existing interpreter.
    set -- "$@" --python "$python" --no-install-package rpi-gpio
fi

# The fan runs as root for GPIO, but uv writes as the owner of the environment.
if [ -d .venv ]; then
    owner=$(stat -Lc '%u' .venv)
else
    owner=$(stat -c '%u' .)
fi
if [ "$owner" = 0 ]; then
    "$@"
else
    sudo -n -H -u "#$owner" -- "$@"
fi

# Avoid leaving root-owned bytecode inside a pi-owned environment.
exec "$python" -B -u main.py
