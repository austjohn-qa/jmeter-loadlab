#!/usr/bin/env bash
# Run LoadLab on this machine without Docker. Usage: ./run_local.sh   then open http://localhost:8080
set -euo pipefail
cd "$(dirname "$0")"
[ -f .env ] || { cp .env.example .env; chmod 600 .env; echo "Created .env - set APP_PASSWORD in it, then run again."; exit 1; }
# read KEY=VALUE lines (values may contain spaces); skip comments and blanks
while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in ''|\#*) continue ;; esac
  export "${line%%=*}=${line#*=}"
done < .env
export DATA_DIR="$PWD/data"
export JMETER_HOME="${JMETER_HOME_LOCAL:-$HOME/tools/apache-jmeter-5.6.3}"
[ -x "$JMETER_HOME/bin/jmeter" ] || { echo "JMeter not found at $JMETER_HOME (set JMETER_HOME_LOCAL in .env)"; exit 1; }
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q -r app/requirements.txt
cd app
exec ../.venv/bin/uvicorn main:app --host 127.0.0.1 --port "${PORT:-8080}"
