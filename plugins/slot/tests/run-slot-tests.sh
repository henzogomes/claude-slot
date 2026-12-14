#!/bin/bash
# Full slot test suite (about 7 min). Runs DIRECTLY, outside the queue: the tests use isolated
# state dirs and fake loads, mostly sleep, and start no containers.
# Usage: run-slot-tests.sh [path/to/slot]   (default: this repo's plugins/slot/bin/slot)
# Scratch files go to $SLOT_TEST_TMPDIR (default: a fresh folder under the system temp dir).
set -u
cd "$(dirname "$0")" || exit 70
export SLOT_BIN="${1:-$(cd .. && pwd)/bin/slot}"
[ $# -gt 0 ] && shift
if [ -n "${SLOT_TEST_TMPDIR:-}" ]; then
  export TMPDIR="$SLOT_TEST_TMPDIR"
  mkdir -p "$TMPDIR"
fi
# The suites run outside a Claude Code session: a session's CLAUDE_PID / CLAUDE_CODE_SESSION_ID
# would change the session tags that some tests check.
exec env -u CLAUDE_PID -u CLAUDE_CODE_SESSION_ID -u SLOT_RULES -u SLOT_GUARD SLOT_STATUS_VERBOSE=1 \
  python3 -m unittest \
  test_slot_v2_light2 test_slot_trial test_slot_light2 test_session_tags test_readable_status \
  test_live_status test_foreign_cap test_u_checks test_recent test_stats test_z test_c test_linux_probes \
  test_rules test_guard test_session_context test_owner_watch "$@"
