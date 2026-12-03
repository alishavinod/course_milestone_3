#!/usr/bin/env bash
# Self-check for C.6 (request validation, group mentions and @here across nodes). Prints PASS/FAIL per rule in /spec/c/c-6.md.
# Usage: bash /spec/c/checks/check_c_6.sh      Exit 0 only if every rule passes.
set -u
. "$(dirname "${BASH_SOURCE[0]}")/scen.sh"

boot; scenario c_6.py 6.1 6.2 6.3 6.4 ; finish
