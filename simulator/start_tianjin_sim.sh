#!/usr/bin/env bash
set -e
cd -- "$(dirname -- "$0")"
exec "${SIM_PYTHON:-../.venv/bin/python}" -X utf8 -m tianjin_sim.server --host 0.0.0.0 --port "${SIM_PORT:-8004}"
