#!/usr/bin/env bash
set -euo pipefail
umask 077

DATA_DIR=/data/local-identity-loop
# The review UI does not start an MQTT client. Keep option values out of shell code.
demo_mode="$(python3 - /data/options.json <<'PY'
import json
import sys


def read_options(path):
    defaults = dict(demo_mode=False, log_level="info", mqtt_host="", mqtt_port=1883,
                    frigate_topic="frigate/+/person/snapshot")
    try:
        with open(path, encoding="utf-8") as stream:
            options = json.load(stream)
    except (OSError, ValueError, RecursionError):
        return defaults
    if not isinstance(options, dict):
        return defaults
    values = {**defaults, **options}
    if (type(values["demo_mode"]) is not bool
            or values["log_level"] not in ("debug", "info", "warning", "error")
            or not isinstance(values["mqtt_host"], str)
            or type(values["mqtt_port"]) is not int or not 1 <= values["mqtt_port"] <= 65535
            or not isinstance(values["frigate_topic"], str) or not values["frigate_topic"].strip()):
        return defaults
    return values


print("true" if read_options(sys.argv[1])["demo_mode"] is True else "false")
PY
)"

if [[ "$demo_mode" == true ]]; then
    exec local-front-door-ai --data-dir "${DATA_DIR}" ui --ha-ingress --port 8765 --demo
fi
exec local-front-door-ai --data-dir "${DATA_DIR}" ui --ha-ingress --port 8765
