#!/bin/bash
# Full slot test suite (about 2 min; about 3.5 min with SLOT_TEST_JOBS=1). Runs DIRECTLY, outside
# the queue: the tests use isolated state dirs and fake loads, mostly sleep, and start no containers.
# Usage: run-slot-tests.sh [path/to/slot] [unittest options]   (default: this repo's plugins/slot/bin/slot)
# Scratch files go to $SLOT_TEST_TMPDIR (default: a fresh folder under the system temp dir).
#
# The modules run in two groups at the same time, as two unittest processes: most of the time is
# spent waiting for queue polls, not on the CPU, and every test uses its own state folder.
# SLOT_TEST_JOBS=1 runs them all in one process, one after the other.
set -u
cd "$(dirname "$0")" || exit 70
export SLOT_BIN="${1:-$(cd .. && pwd)/bin/slot}"
[ $# -gt 0 ] && shift
if [ -n "${SLOT_TEST_TMPDIR:-}" ]; then
  export TMPDIR="$SLOT_TEST_TMPDIR"
  mkdir -p "$TMPDIR"
fi
# test_live_status sends Ctrl-C to a child, so it stays in group 1: group 2 runs as a background
# job of this script, which ignores SIGINT, and its children inherit that.
GROUP1="test_slot_v2_light2 test_slot_light2 test_browser_lock test_live_status test_guard
  test_install_cli test_z"
GROUP2="test_lowcpu test_slot_trial test_owner_watch test_locks test_u_checks test_c test_foreign_cap
  test_readable_status test_session_context test_stats test_linux_probes test_session_tags test_rules
  test_recent"

# The suites run outside a Claude Code session: a session's CLAUDE_PID / CLAUDE_CODE_SESSION_ID
# would change the session tags that some tests check.
suite() {
  env -u CLAUDE_PID -u CLAUDE_CODE_SESSION_ID -u SLOT_RULES -u SLOT_GUARD SLOT_STATUS_VERBOSE=1 \
    python3 -m unittest "$@"
}

if [ "${SLOT_TEST_JOBS:-2}" = 1 ]; then
  # shellcheck disable=SC2086
  suite $GROUP1 $GROUP2 "$@"
  exit $?
fi

out2=$(mktemp "${TMPDIR:-/tmp}/slot-tests-group2.XXXXXX") || exit 70
# shellcheck disable=SC2086
suite $GROUP2 "$@" >"$out2" 2>&1 &
pid2=$!
# Ctrl-C or TERM stops the second group too, by its exact PID (a background job of a script
# ignores SIGINT, so it gets TERM).
trap 'kill -TERM "$pid2" 2>/dev/null' INT TERM
# shellcheck disable=SC2086
echo "== group 1:" $GROUP1 >&2
# shellcheck disable=SC2086
suite $GROUP1 "$@"
rc1=$?
wait "$pid2"
rc2=$?
# shellcheck disable=SC2086
echo "== group 2:" $GROUP2 >&2
cat "$out2" >&2
rm -f "$out2"
if [ "$rc1" -ne 0 ] || [ "$rc2" -ne 0 ]; then
  echo "FAILED: group 1 exit $rc1, group 2 exit $rc2" >&2
  exit 1
fi
echo "== both groups passed" >&2
exit 0
