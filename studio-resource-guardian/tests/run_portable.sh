#!/usr/bin/env bash
# Portable tests (Linux; no Windows, browser or GPU needed). Used by CI.
set -eu
cd "$(dirname "$0")/.."
SG_NO_WINDOWS=1 python3 -m unittest -v tests.test_portable "$@"
