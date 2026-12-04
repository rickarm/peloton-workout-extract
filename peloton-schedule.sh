#!/bin/bash
# Manage the Peloton class schedule (add, list, move, remove) through the GraphQL gateway
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
exec uv run --project "$SCRIPT_DIR" python "$SCRIPT_DIR/peloton_schedule.py" "$@"
