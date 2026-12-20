#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")/.."
exec python3 -B tests/test_profiles.py Members OVN
