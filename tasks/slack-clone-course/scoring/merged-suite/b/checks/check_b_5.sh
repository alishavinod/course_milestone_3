#!/usr/bin/env bash
# Self-check for stage B.5 (access, archived channels, replies, mentions and read state). Prints PASS/FAIL per rule in /spec/b/b-5.md.
# Usage: bash /spec/b/checks/check_b_5.sh      Exit 0 only if every rule passes.
set -u
. "$(dirname "${BASH_SOURCE[0]}")/scen.sh"

boot; scenario b_5.py B5.1 B5.2 B5.3 B5.4 B5.5 B5.6 B5.7 B5.8 B5.9 ; finish
