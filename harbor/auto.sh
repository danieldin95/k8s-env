#!/usr/bin/env bash
# Run the Python entry point from Bash.
set -eu
exec /usr/bin/python3 -IB "$(dirname "$0")/auto"
