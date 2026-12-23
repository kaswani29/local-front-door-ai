#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
venv="${LOCAL_IDENTITY_VENV:-$HOME/.local/share/local-identity-loop/venv}"
python="${PYTHON:-python3}"
"$python" -c 'import sys; assert sys.version_info >= (3,10), "Python 3.10+ required"'
"$python" -m venv "$venv"
"$venv/bin/python" -m pip install --upgrade pip
"$venv/bin/python" -m pip install '.[vision,mdns,yaml]'
"$venv/bin/local-identity-loop" providers
printf 'Activate with . "%s/bin/activate"\n' "$venv"
