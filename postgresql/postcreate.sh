#!/usr/bin/env bash
# Compatibility entry for existing PolarStar commands.
set -eu
exec /usr/bin/python3 -IB "$(dirname "$0")/postcreate.py"
