#!/bin/sh
set -eu

cd "$(dirname "$0")"
python="$PWD/.venv/bin/python"

if ! "$python" -c 'import sqlalchemy' 2>/dev/null; then
    # Add the database dependency to the existing fan environment as its owner.
    # This keeps the installed Pi GPIO driver and avoids pulling in a compiler.
    uv=$(command -v uv || printf '%s\n' /home/pi/.local/bin/uv)
    requirement=$("$python" -c '
import tomllib
with open("pyproject.toml", "rb") as config:
    dependencies = tomllib.load(config)["project"]["dependencies"]
print(next(item for item in dependencies if item.startswith("sqlalchemy")))
')
    set -- "$uv" pip install --python "$python" "$requirement"
    owner=$(stat -c '%u' .venv)
    if [ "$owner" = 0 ]; then
        "$@"
    else
        sudo -n -H -u "#$owner" -- "$@"
    fi
fi

exec "$python" -u main.py
