# slot

One machine, many Claude Code sessions, one queue for the heavy jobs.

When several sessions and their sub-agents share a laptop, they start test suites, builds and pushes at
the same time, and every one of them gets slower. slot makes them take turns: a job waits for its seat,
runs, and hands the seat to the next one. The command keeps its own exit code and output.

- **heavy** (1 seat): test suites, typechecks, builds, pushes. The shortest expected job goes first, and
  a job that has waited 10 minutes goes ahead.
- **light** (2 seats): lint and small unit tests. They run beside the heavy job while memory is healthy.
- **lowcpu** (2 seats): long jobs that mostly wait, like a device session or a soak test.
- **Named locks**: one owner at a time for a shared thing, like a test database or a browser.

See it move: [henzogomes.github.io/claude-slot](https://henzogomes.github.io/claude-slot/).

## Install

In Claude Code:

```
/plugin install slot --marketplace henzogomes/claude-slot
```

Then restart the session, or run `/reload-plugins`.

## Try it

Ask Claude, in any session:

1. "Run the test suite through slot." Claude runs `slot run --label "test suite" -- <your test command>`
   and waits for its turn if another session is busy.
2. "What is running on this machine, and who is waiting?" or `/slot:status`: every running and waiting job,
   with its session, wait and run time.
3. "Run the database tests and make sure nobody else uses the test database meanwhile." Claude runs
   `slot run --lock testdb --label "db tests" -- <your test command>`.
4. `/slot:stats`: how long jobs waited and ran, from the job log.

`/slot:doctor` checks that everything slot needs works on your machine.

To watch the queue from your own terminal, run `/slot:install-cli` once, then `slot status` there (or
`~/.claude/bin/slot status`). It writes a launcher to `~/.claude/bin/slot` and links it from
`~/.local/bin/slot`, replacing nothing of yours. If you uninstall, delete the ones it wrote.

## What it does in your sessions

slot works through hooks, so it is active in every session while the plugin is enabled:

| When | What the hook does | How to change it |
| --- | --- | --- |
| A session starts | Adds a short block of rules to the session's context: which jobs go through the queue and how. | Disable the plugin |
| Claude is about to run a Bash command | If it is a heavy job outside the queue, Claude gets a note to use `slot run`. The command still runs. | `SLOT_GUARD=deny` blocks it instead, `SLOT_GUARD=off` says nothing |
| Claude is about to use a browser tool of an MCP server (`browser_*`, except the Claude in Chrome extension) | Takes the `browser` lock for the session, so two sessions do not open the same browser profile. If another session keeps it for 10 minutes, the call is denied and Claude is told who holds it. | `"browser_lock": false` in `~/.config/slot/rules.json` |
| Claude closed that browser | Releases the lock. | same |

It also adds the `slot` command to the Bash tool's `PATH`, and keeps the machine from idle sleep while a
job runs (`caffeinate` on macOS, `systemd-inhibit` on Linux).

slot never changes your permission settings, and it does not approve commands for you. If one of its hooks
fails, your command or tool call goes ahead.

## Your data

Everything stays on your machine. slot makes no network requests of its own and has no telemetry.

It keeps its queue and logs in `~/.claude/state/slot/`: the commands (first 500 characters) and labels of its jobs, the folder
and session they came from, times, exit codes, and peak memory and CPU. Commands that the guard warned about
are logged there too. Do not put secrets on a command line you run through slot. Uninstalling keeps
that folder; delete it by hand when no job is waiting or running.

## Requirements

macOS or Linux, and Python 3.9 or newer as `python3`. No other packages. Windows is not supported.

## Help

- Full documentation: [the project README](https://github.com/henzogomes/claude-slot#readme), or
  `slot --help`.
- Problems and questions: [GitHub issues](https://github.com/henzogomes/claude-slot/issues).

MIT license.
