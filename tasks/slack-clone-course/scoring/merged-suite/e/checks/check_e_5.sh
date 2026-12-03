#!/usr/bin/env bash
# Check for E.5. Prints PASS/FAIL per rule in /spec/e/e-5.md.
# Usage: bash /spec/e/checks/check_e_5.sh      Exit 0 only if every rule passes.
set -u
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

boot; scenario e_5.py 5.1 5.2 5.3 5.4 5.5 5.6 ; finish
