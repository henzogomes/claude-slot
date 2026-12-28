# claude-slot

A Claude Code plugin that packages **slot**, a machine-wide job queue for heavy developer jobs:
test runs, typechecks, builds and pushes whose git hooks run them.

**Presentation:** [henzogomes.github.io/claude-slot](https://henzogomes.github.io/claude-slot/), a short tour in
English and Portuguese with a live simulation of the queue.

![slot status with made-up jobs: one heavy, two light and two lowcpu jobs running, two heavy jobs and one light job waiting, and the recently finished jobs](docs/slot-status.png)

When several Claude Code sessions (and their sub-agents) share one machine, they tend to start
test suites and pushes at the same time. Four suites at once can push the load average past 40,
fill swap and make every run slower than running them one after the other. slot puts those jobs
in one queue per machine:

- **One heavy job at a time.** `slot run -- <command>` waits its turn, runs the command, and
  hands the seat to the next job. Exit code, stdin, stdout and stderr are the command's own.
- **A light lane.** Short jobs (lint, a few unit tests, commit gates) declared with
  `--weight light` get two seats of their own and may run beside the heavy job, as long as
  memory is healthy.
- **A lowcpu lane.** Long jobs that mostly wait (real-time runs, device sessions, soak tests that
  sleep), declared with `--weight lowcpu`, get two seats of their own so they do not hold the heavy
  seat while the processor is idle. A job that turns out to be busy counts as a heavy job.
- **Shortest job first, with aging.** The heavy queue runs the job with the shortest expected
  run time first (`--est`, else the median of past runs of the same kind). A job that has waited
  10 minutes goes ahead of younger ones, so nothing waits forever.
- **Sleep-aware timing and keep-awake.** Waits and run times leave out the time the machine
  slept, and the machine is kept from idle-sleeping while a job runs (macOS `caffeinate`, Linux
  `systemd-inhibit` where systemd runs).
- **Named locks.** `slot run --lock browser -- ...` and `slot lock acquire browser` give one owner
  at a time a shared resource the lanes know nothing about (a browser, a dev server, a test DB).
  Sessions that drive a browser through an MCP server take the `browser` lock on their own.
- **Visible.** `slot status` shows who runs, who waits and why; `slot stats` analyses the log.

The plugin adds `slot` to the Bash tool's PATH, a SessionStart hook that tells every session how
to use the queue, a PreToolUse guard that notices heavy commands run outside it, a hook that holds
the `browser` lock while a session uses an MCP browser, and four commands: `/slot:status`,
`/slot:stats`, `/slot:doctor`, `/slot:install-cli`.

slot is a single Python 3 file with no dependencies beyond the standard library.

## Install

1. **Check the prerequisites.**
   - Claude Code (`claude --version`).
   - Python 3.9 or newer as `python3`: `python3 --version`.
   - macOS or Linux. Windows is not supported (slot exits 70 there without running anything).

2. **Install the plugin.** One command adds the marketplace and installs slot. From a shell
   (Claude Code 2.1.292 or later):

   ```
   claude plugin install slot --marketplace henzogomes/claude-slot
   ```

   or in Claude Code:

   ```
   /plugin install slot --marketplace henzogomes/claude-slot
   ```

   The repository is public, so no GitHub account or key is needed.

   On an older Claude Code, use two commands: `/plugin marketplace add henzogomes/claude-slot`, then
   `/plugin install slot@claude-slot`.

   Then restart the session, or run `/reload-plugins`.

   **Recommended: turn on auto-update.** Auto-update is off by default for marketplaces like this
   one, so without it you stay on the version you first installed. Open `/plugin`, go to
   **Marketplaces**, select `claude-slot` and turn on auto-update. Fixes then arrive on their own
   (a session picks them up after a restart or `/reload-plugins`).

3. **Verify.**
   - Ask Claude to run `slot --help` with the Bash tool: it prints the full documentation.
   - `/slot:doctor` prints which `slot` runs, whether a rules file is present, and the machine
     probes slot relies on (memory, swap, process table, keep-awake).
   - A new session starts with a short "slot (machine-wide job queue) is installed" rules block
     in its context.
   - `/slot:status` shows the queue (empty on a fresh machine).

4. **Don't copy the rules into your `CLAUDE.md`.** The startup hook gives every session slot's
   rules (the block checked in step 3), so there is nothing to add. If your `CLAUDE.md` already has
   a section about an older `slot`, shorten it to a pointer or remove it, so the two never disagree.

5. **Optional settings.**
   - A [rules file](#rules-file) for team- or machine-specific rules (which repositories start
     containers, extra light-lane kinds, commands to refuse).
   - The [guard mode](#the-guard) `SLOT_GUARD` (`warn`, `deny` or `off`).
   - Which MCP tools take the [browser lock](#browser-lock), or `"browser_lock": false` in the
     rules file to turn it off.
   - What happens to a running job whose session is gone: `SLOT_ORPHAN=stop` stops it; by
     default it is marked and keeps running (see [When a session ends](#when-a-session-ends)).
   - How often a waiting heavy job looks at the queue: `SLOT_QUEUE_POLL`, in seconds (default 1;
     the wait between looks is 1-2 times that for the first three places and 2-5 times further
     back; an invalid value or one at or below 0 means the default).

6. **Your own terminal (optional).** The plugin puts `slot` on the `PATH` of Claude's Bash tool
   only. To use it from your terminal too, run `/slot:install-cli` once in Claude Code. It writes
   a launcher to `~/.claude/bin/slot`, which always runs the newest installed version, and links
   it from `~/.local/bin/slot`. Then, in a terminal:

   ```
   slot status                  # or ~/.claude/bin/slot status, if ~/.local/bin is not on your PATH
   ```

   It replaces no file it did not write (a launcher you edited counts as yours), makes no link when
   another `slot` is already on your `PATH`, and edits no shell startup file.

7. **Updating.** With auto-update on (step 2), there is nothing to do. By hand: run
   `/plugin marketplace update claude-slot`, then `/plugin` to update the installed plugin, and
   restart the session. A new version only appears when the plugin's version number changes.
   Sessions that were already open keep running the old version until they are restarted (the
   old version's folder stays in the plugin cache for a while, and their `PATH` still points at
   it), so restart every open session after an update.
   `slot status` lists those sessions on an `old hooks` line under its header, with the version
   each one loaded (worked out from when it started and when each version was installed). A
   session is listed only when what it loaded at start differs from the newest version: the hook
   files, the slash commands, or `HOOK_REV` in `bin/slot`. A release that changes only the `slot`
   command itself asks for no restarts. A session that ran `/reload-plugins` instead of restarting
   may still be listed there.

8. **Uninstalling.** `/plugin uninstall slot@claude-slot` (and, if you like,
   `/plugin marketplace remove claude-slot`). The queue state and job log in
   `~/.claude/state/slot/` are kept, so a reinstall picks up the history. To remove them by hand,
   make sure no `slot run` is waiting or running (`slot status`), then delete that folder.
   If `/slot:install-cli` wrote them, also delete `~/.claude/bin/slot` (its second line names the
   command) and the `~/.local/bin/slot` link that points at it. Leave a `slot` of your own alone.

9. **Troubleshooting.**
   - *Marketplace add fails* (permission denied, repository not found): check that your GitHub
     account can open the repository in a browser, then test `ssh -T git@github.com` (or
     `gh auth status` for HTTPS). A key behind a host alias needs the alias in the URL.
   - *`slot: command not found` in the Bash tool:* the plugin is disabled or the session was not
     reloaded. Check `/plugin`, then restart the session or run `/reload-plugins`.
   - *An older `slot` runs instead of the plugin's:* plugin `bin/` folders come AFTER your own
     PATH entries, so a `slot` already on your PATH wins. `command -v slot` in the Bash tool shows
     which file runs; `/slot:doctor` compares it with the plugin's copy. Remove or rename the old
     copy to use the plugin's. Both use the same state folder, so the queue is shared either way.

## Using slot

```
slot run --label "api tests" --est 240 -- pytest -q tests/api
slot run --weight light --label "lint" -- ruff check .
slot run --weight lowcpu --label "integration run" --est 1200 -- ./run-integration.sh
slot run --class batch --label "full suite" --est 900 -- yarn test
slot run --label "push feature/x" -- git push origin feature/x
slot status            # live view in a terminal (q quits); one snapshot otherwise (--once forces it)
slot stats --since 24h # waits per lane, session and kind of job; light-lane candidates
slot log --tail 20     # the last finished jobs
slot --version         # the plugin version this slot runs (also on the status header)
```

Rules of thumb (the SessionStart hook gives sessions the same list):

- Put the **real command** after `--`, never a wrapper script: slot picks the lane from the
  command and cannot see inside a script.
- Give a real `--est` in seconds: the heavy queue runs the shortest predicted job first.
- A queued job can wait longer than the Bash tool's 10-minute limit: start `slot run` with
  `run_in_background` and wait for its completion notification, never a poll loop.
- `--weight light` only for lint-class jobs and small unit tests with no containers. When
  unsure, heavy.
- `--weight lowcpu` for long jobs that use little processor time (see [Lowcpu lane](#lowcpu-lane)).
- `--class batch` for full suites and benchmarks, so pushes and targeted tests go first.
- `--urgent` only for work that blocks a merge or a teammate. It never preempts a running job.
- Exit 124 = `--max-wait` expired; 70 = slot internal error; 69 = the session that queued the
  job ended before its turn. In all three cases nothing ran: never run the command outside the
  queue instead.
- `slot run` inside a job that already holds a seat (for example a pre-push hook that calls
  `slot run` itself) runs at once: nested calls never deadlock.
- To stop a job, signal the PID of its `slot run` wrapper; slot forwards it to the job's process
  group. slot never kills anything by name.

`slot --help` documents every option, lane rule, environment variable and log field.

## Lowcpu lane

Some jobs take many minutes and use little processor time: they run in real time, wait on a device
or sleep on I/O. In the heavy lane each one keeps every build and test run waiting while the
processor sits idle. Declare such a job with `--weight lowcpu`:

```
slot run --weight lowcpu --label "device session" --est 1800 -- ./device-session.sh
```

- **Explicit only.** Nothing moves to this lane on its own. Without the flag a job is heavy, as before.
- **Seats.** Two, first come first served (`--urgent` goes first), beside the heavy and light lanes.
  A lowcpu job waits, without a seat, while free memory is short, the running heavy job is pushing
  the machine into swap on disk, or Linux reports memory pressure (the light lane's gate, with the
  same settings). It starts anyway once the
  gate itself has kept it waiting for 10 minutes; time spent waiting for a seat does not count.
- **What not to put there.** Builds, test suites, typechecks, and anything that starts containers
  (their processor time is spent outside the job's processes, so the guard cannot see it).
- **The processor guard.** slot measures the processor time of the job's process tree. When it
  averages 150% (one and a half cores) or more over the last 60 seconds, the job is marked
  `busy: label it heavy` in `slot status` and says so on stderr. Until it calms down or ends it
  **counts as a heavy job**: with the default `heavy_max` of 1 no new heavy job starts, with 2 one can
  still run beside it. **No new lowcpu job starts** either (`--urgent` included), so a heavy job waits
  at most for the lowcpu jobs that already run, never for a chain of them. Nothing is stopped or
  moved, and a heavy job already running keeps running. The log record
  gets `cpu_busy: true` and `busy_s`. Change it with `SLOT_LOWCPU_BUSY_PCT` (percent of one core; 0 =
  off), `SLOT_LOWCPU_WINDOW` and `SLOT_LOWCPU_SAMPLE` (seconds).
- **Limits of the guard.** It does not see processes that detach from the job. On macOS it also
  misses processes that start and end between two samples (every 5 seconds). Linux counts those
  through their parent, but only when the parent waits for them: not when it ignores `SIGCHLD`, for
  example.
- **Nested jobs.** A `slot run` inside a lowcpu job runs at once, as in the other lanes. One that lost
  `SLOT_HELD` (after `env -i`, for example) queues; the lowcpu job then gives its seat up
  until that child is done, so the two never wait for each other, as in the light lane. The guard
  does not measure the job in that time.
- **Kill switch.** `echo 1 > ~/.claude/state/slot/lowcpu_max` leaves one seat; `echo 0 > ...` turns the
  lane off, so new `--weight lowcpu` jobs queue in the heavy lane instead (jobs already queued or
  running in the lane finish there, one at a time). `SLOT_LOWCPU_MAX` does the same for one process
  and wins over the file.
- **Older sessions.** Sessions still on a release before 0.4.0 keep working: their jobs use the heavy
  and light lanes as before. Their `slot status` does not show this lane, and a heavy job queued by
  an older `slot` does not wait for a busy lowcpu job. An older `slot` rejects `--weight lowcpu`
  (exit 2, nothing runs), and one called from inside a lowcpu job does not recognise the job's seat,
  so it queues instead of running at once. Restart old sessions after updating.

## Named locks

Lanes decide how many jobs run at once; they do not give anyone a resource. A named lock does: one
owner at a time, the others wait in line (first come, first served).

For one command, add `--lock` to `slot run`. The job holds the lock exactly while it runs:

```
slot run --lock testdb --label "db tests" --est 120 -- pytest -q tests/db
```

For work that spans many tool calls, take a lease, do the work, release it (for a browser driven
through an MCP server the plugin does this on its own, see [Browser lock](#browser-lock)):

```
slot lock acquire browser --label "checkout smoke"   # waits its turn, exits 0 holding the lock
# ... many browser tool calls ...
slot lock release browser
slot lock status                                      # held locks, owners, waiters (also in slot status)
```

- The lease belongs to the Claude Code session that took it (outside Claude Code: the shell that
  ran `slot lock acquire`). Acquiring again from the same session returns at once and renews it, and
  that session's own `slot run --lock browser` jobs run under it without waiting.
- A lease frees itself when its session is gone (watched like a job's session, see
  [When a session ends](#when-a-session-ends)) or after its maximum hold time: `--max-hold SECS`,
  else `SLOT_LOCK_MAX_HOLD`, **default 2 hours**. A crashed agent never blocks a lock for long.
- Same exit codes as `slot run`: 124 = `--max-wait` expired, 70 = internal error, 69 = the session
  is gone; in all of them nothing is held. A queued `slot lock acquire` can wait longer than the Bash
  tool's 10-minute limit: start it with `run_in_background`, or give it a `--max-wait`.
- **Locks and lanes.** A `slot run --lock` job waits for its lock *before* it joins its lane, so
  waiting for a lock never holds or blocks a heavy or light seat. Once the lock is free and the job is
  first in line, it joins the lane queue (keeping its place in the lock's line) and takes the lock
  with its seat. A job that already holds a seat (a nested `slot run --lock` inside a job) never
  queues behind other waiters, only behind the current holder, so the lanes cannot deadlock on a lock.
  Several `--lock` options are taken together, in name order.
- Names: 1-64 lowercase letters, digits, `.`, `_` or `-`, starting with a letter or digit
  (lowercase only, so a name means the same lock on case-insensitive macOS volumes and on Linux).

`slot --help` (NAMED LOCKS) has the details and the limits.

## Browser lock

An MCP server that drives a browser (Playwright-style tools such as `mcp__<server>__browser_navigate`,
`..._browser_click`, `..._browser_close`) keeps its browser profile open until its close tool is
called. A second session that starts browsing meanwhile fails with "Browser is already in use". The
plugin prevents that with a PreToolUse and a PostToolUse hook on MCP tools, with nothing to set up:

| tool call | what the hook does |
| --- | --- |
| any MCP tool that is not a browser tool | Nothing (it leaves at once, with no output). |
| a tool of the Claude in Chrome extension (`mcp__claude-in-chrome__...`) | Nothing: it works in tabs of the Chrome you have open, so there is no profile to clash over. |
| a browser tool, before it runs | `slot lock acquire browser` for the session, waiting up to 10 minutes. The first call takes the lock and Claude gets a note to call the close tool when done; later calls renew the lease at once and say nothing. |
| a browser tool, lock still held by another session after 10 minutes | The call is **denied**, with the holder (session, label, how long it has held it) as the reason. Claude can do other work and try again later. |
| the close tool, after it succeeded | `slot lock release browser` for the session. |

- **Close the browser when you are done.** The lock is released when the browser's close tool
  succeeds, so a session that leaves its browser open keeps other sessions waiting. The startup
  message tells every session this.
- **`max_hold` is an idle timeout.** Every browser call renews the lease, so the maximum hold
  (`max_hold`, default 7200 seconds = 2 hours, or `SLOT_LOCK_MAX_HOLD`) counts from the session's
  last browser call, not from the first: long browser work keeps the lock. A session that forgets
  to close the browser keeps other sessions waiting until it ends (see
  [When a session ends](#when-a-session-ends)) or until `max_hold` has passed since its last browser
  call. A shorter `max_hold` frees the *lock* sooner, but not the browser profile: the forgetful
  session's MCP server still has the profile open, so the next session gets "Browser is already in
  use" from the browser server instead of waiting its turn.
- **The lease belongs to the session**, not to the hook process: Claude Code gives hooks the
  session's `CLAUDE_PID`, as it does for Bash commands (without it, the hook takes the nearest parent
  process that has a Claude Code session file). A session therefore never waits for its own
  lock, its sub-agents share it, and its own `slot run --lock browser` jobs run under it.
- **Fail open.** Only a lock held by someone else for the whole wait blocks a call. When slot
  itself fails (an internal error, exit 70), the session cannot be identified, or anything else goes
  wrong in the hook, the browser call goes ahead without the lock and the user sees a short
  `slot browser lock: ...` warning. The hook never blocks work because of its own failure.
- **No release at session end.** A session that ends stops its MCP servers, which closes the
  browser, and its lease is freed when the next waiter finds the session gone (after
  `SLOT_OWNER_GRACE`, 30 seconds by default). A `SessionEnd` hook would save those seconds but
  would also release the lock on `/clear` and on "move to background", where the MCP server and its
  browser can keep running; so there is none.
- `slot status` and `slot lock status` show the lease like any other (label
  `<project>: browser tools (<server>)`).
- It costs about 50 ms per MCP tool call whose name has no `__browser_` while the rules file has no
  `browser_lock` key (bin/slot is not loaded then), and about 70 ms otherwise.

The [rules file](#rules-file)'s `browser_lock` key changes which tools count and the lock they take,
or turns the hook off:

```json
{
  "browser_lock": {
    "tools": ["^mcp__(?!claude-in-chrome__).+__browser_[A-Za-z0-9_]+$", "^mcp__chrome-devtools__"],
    "close": ["__browser_close$", "__close_page$"],
    "lock": "browser",
    "max_wait": 600,
    "max_hold": 7200
  }
}
```

| key | default | meaning |
| --- | --- | --- |
| `tools` | `["^mcp__(?!claude-in-chrome__).+__browser_[A-Za-z0-9_]+$"]` | Regular expressions searched in the tool name: a tool that matches any of them is a browser tool. |
| `close` | `["__browser_close$"]` | Which browser tools release the lock (after they succeed). |
| `lock` | `"browser"` | The lock's name. Use one name per browser profile that sessions share. |
| `max_wait` | `600` | Seconds a browser call waits for the lock before it is denied (0-600; the hook's own timeout is 660). |
| `max_hold` | `7200` (or `SLOT_LOCK_MAX_HOLD`) | The lease's maximum hold in seconds (60-86400), counted from the last browser call: an idle timeout (see above). |

**One lock for every browser server, by default.** The default pattern matches the `browser_*` tools
of *every* MCP server except the Claude in Chrome extension, and they all share the single lock `browser`. That is right when the servers
use the same browser profile. Two servers with separate profiles, or a Playwright server started
with `--isolated` (a fresh profile per session), never clash, yet they are serialised for nothing.
Split them with `tools` and `lock`: a rules file can only describe one browser lock, so name the
servers that share a profile and leave the others out:

```json
{"browser_lock": {"tools": ["^mcp__playwright__browser_"], "lock": "browser-playwright"}}
```

Here only the `playwright` server's tools take the lock (`browser-playwright`); every other
server's browser tools run without one. When no server shares a profile, turn the hook off with
`"browser_lock": false`.

`"browser_lock": false` turns the hook off; `true` or no key means the defaults. A bad value makes
the whole rules file count as malformed (as for any other key): slot warns and runs with the
built-in rules, and the browser lock with its defaults, until the file is fixed.

## The guard

The PreToolUse hook looks at every Bash command Claude is about to run. When a simple command in
it runs a heavy job (a test runner, a typecheck or build, `git push`, `git commit` with hooks)
and is not already inside `slot run ... --`, it acts according to `SLOT_GUARD`:

| `SLOT_GUARD` | effect |
| --- | --- |
| `warn` (default) | Claude gets a note: run it as `slot run --label ... --est ... -- <command>` in the background. The command still runs; permission prompts are unchanged. |
| `deny` | The tool call is blocked with the same text as the reason, so Claude retries through slot. |
| `off` | Nothing. |

Set it for every session in the `env` block of your Claude Code settings, for example
`"env": {"SLOT_GUARD": "deny"}` in `~/.claude/settings.json`.

The guard uses slot's own classification (it loads `bin/slot` as a module), understands
`&&`, `||`, `;`, pipes, `cd x && ...`, `env A=B ...`, `VAR=1 cmd`, `timeout`, `sh -c "..."`, and
ignores quoted text and here-documents. `git push --no-verify` and `git commit --no-verify` run
no hooks and are not flagged, and neither are `git commit` / `git push` in a repository that has none
of the hooks that command runs (commit: `pre-commit`, `prepare-commit-msg`, `commit-msg`,
`post-commit`; push: `pre-push`), looking for an executable hook in the folder `git rev-parse --git-path hooks` names, which follows
`core.hooksPath`, husky and worktrees; `cd dir &&` and `git -C dir` are followed. Test, build and
typecheck commands are flagged in every folder.

The guard also leaves alone any command that `slot run` would move to the light lane on its own (the
automatic light lane: the built-in kinds and the [rules file](#rules-file)'s `auto_light` rules); it
calls the same function the queue uses, so the two never disagree. So when a repository's hooks only
lint or scan for secrets, one `auto_light` rule for its `git commit` / `git push` makes those run in
the light lane under `slot run` and silences the guard for them; commits and pushes that slot would
run heavy are still flagged (and denied under `deny`). `SLOT_AUTO_LIGHT=0` turns both off.

Every warning or denial is logged as one JSON line in `~/.claude/state/slot/guard.jsonl` (time, mode,
session id, cwd, command, kind of job); commands the guard leaves alone are not logged. It takes
about 60-120 ms per Bash call, and any error inside it means it stays silent: it never breaks a
session.

## When a session ends

A Claude Code session puts its own process id in `CLAUDE_PID` for every command it runs, and
`slot run` records that process (and its start time, so a reused PID never counts as the same
session). A session that closes normally signals its commands and the wrapper cleans up; one that
is killed with `kill -9` or crashes does not, so slot checks the session itself, every 5 seconds
(`SLOT_OWNER_POLL`), while a job waits and while it runs:

| job | when its session is gone |
| --- | --- |
| queued | It leaves the queue **without running the command**, writes one log record (`owner_gone: true`, `orphan: "left_queue"`) and exits **69**. |
| running | By default it keeps running. `slot status` marks the row `session gone` (`owner_gone` in `--json`), and its log record gets `owner_gone: true`, `orphan: "kept"`. |
| running, `SLOT_ORPHAN=stop` | The job is stopped as if its wrapper got SIGTERM (its process group gets SIGTERM, the seat is freed), logged with `orphan: "stopped"`. |

**Move to background and exit.** With a background task running, `/exit` offers to move the
session to the background. Its process then exits, but the session goes on, with a new process id
and a new session id, under a `claude daemon run` process that several moved sessions can share.
Its jobs are meant to keep going. Claude Code keeps one `<pid>.json` file per session in
`~/.claude/sessions`, and a moved session's file has `kind: "bg"` and the same project folder
(`cwd`) as before. So `slot run` also records the session's project folder (`owner_cwd`, read from
its own session file), and when the session's process looks gone, slot looks through the session
files for a live `kind: "bg"` session with the same project folder. When it finds one, it watches that process
instead: the job stays owned (`slot status` shows `session in background`, the records get
`owner_moved_to` with that pid) until no such session is left. Two sessions in the same folder keep
each other's jobs, the safe direction.

- **Grace.** The move takes a moment, so a session counts as gone only after it has been missing
  for `SLOT_OWNER_GRACE` seconds (default 30) with nothing found in that time.
- **Fallback.** When the project folder could not be recorded, or a check finds something it
  cannot read (the sessions folder, a session file that does not parse, a background session file
  without `cwd` or `pid`), slot uses the older daemon rule for that check: while any
  `claude daemon run` is running, the session counts as alive. When everything was read and
  nothing matches, the session is gone after the grace, even while background sessions of other
  projects run.
- **Why a job was kept.** The holder record (`slot status --json`) and the log record carry
  `owner_kept_by`: `"bg-session"` (kept by a background session in the same folder, which could be
  another session's), `"daemon-fallback"` (kept at least once by the daemon rule) or `null`, plus
  `owner_kept_at` (the first time) and `owner_bg_matches` (the most same-folder background
  sessions seen at once). `slot log` tags those records `kept-by=...`, so a week of logs shows how
  often cleanup was held back.

Set `SLOT_ORPHAN` like `SLOT_GUARD`, in the `env` block of your Claude Code settings. Without
`CLAUDE_PID` (a terminal outside Claude Code) nothing is watched, and `SLOT_OWNER_WATCH=0` turns
the watch off. Any error in the check counts as "alive". A session that is alive but stuck cannot be
told apart from a busy one, so it is not detected.

## Rules file

Team- or machine-specific rules live in a JSON file, never in the code:
`$SLOT_RULES` if set, else `${XDG_CONFIG_HOME:-~/.config}/slot/rules.json`. A missing file means
no extra rules. A malformed file prints one warning on stderr and adds no rules; slot still runs
the job. Keys that start with `_` or `$` are comments.

```json
{
  "_comment": "slot rules for this machine",
  "uses": {
    "host": ["my-web-app"],
    "containers": ["my-api", "my-data-pipeline"]
  },
  "auto_light": [
    {"argv": ["git", "push"], "cwd": "my-data-pipeline", "kind": "data push (hook runs lint only)"}
  ],
  "refuse": [
    {"argv": ["deploy.sh", "--prod"], "message": "deploy.sh refuses --prod from a laptop; use the pipeline"}
  ],
  "browser_lock": {"lock": "browser", "max_wait": 600}
}
```

| key | meaning |
| --- | --- |
| `uses.host`, `uses.containers` | Substrings of the working directory. A heavy job without `--uses` started in a directory with a `containers` marker counts as starting Docker/Testcontainers containers (checked first); one with a `host` marker runs on the host only. Anything else counts as `containers`. This only matters when the second heavy seat is switched on (see "HEAVY PAIRING" in `slot --help`). |
| `auto_light` | Kinds of job measured to be short, which move to the light lane on their own. `argv[0]` is the program's base name; every later word must be among its first `len(argv)` arguments (`["git", "push"]` matches `git push` and `git -q push`). `cwd` (optional) must be a substring of the job's working directory. `kind` is the reason printed and logged. Built in, without a rules file: `yarn install`, and vitest on 1-3 explicit test files. Both the built-in kinds and the rules see the command behind `env` and `timeout` (see below). |
| `refuse` | Commands that would fail at once, refused before they wait in line: slot prints `NOT QUEUED: <message>` and exits 2. `argv[0]` is the base name of a word of the command line (the first such word); every later word must appear after it in the same simple command. |
| `browser_lock` | The [browser lock](#browser-lock) hook: `false` turns it off; an object sets `tools`, `close`, `lock`, `max_wait` and `max_hold`. |

The automatic light lane looks through `env` and `timeout`, so
`env HOME=/tmp/h timeout -k 5 900 build/tests/my_tests` matches a rule for `my_tests`, and so does
`timeout 900 sh -c 'cd build && env A=1 tests/my_tests'`. The wrappers may be nested in any order,
in front of `sh -c` and inside its body, and every simple command of the body still has to be light.
It reads `env` with `-i`, `-u NAME`, `-v`, `-`, `--` and assignments, and `timeout` with `-k`, `-s`,
`-f`, `-p`, `-v`, `--` and the duration (long forms too). Anything else keeps the job heavy: `env -S`
or `-C`, another option, a missing command or duration, an option value or duration taken from a
variable, or `$(...)` in an assignment. A rule that names `env` or `timeout` itself never matches.
Other wrappers (`nice`, `nohup`, `time`, ...) are not looked through.

In an `sh -c` body the `&` or `|` of a redirect does not separate commands: `2>&1`, `>&2`, `<&3` and
`>|file` in any shell, `&>file` and `&>>file` in `bash -c` and `zsh -c`. Under `sh -c`, `&>` keeps the
job heavy, because POSIX sh reads it as a background `&`.

## Platforms

macOS and Linux, Python 3.9 or newer. On Linux slot reads `/proc` (no `procps` needed), uses
PSI memory pressure where the kernel has it, and finds containers through cgroups. Windows is
not supported.

## State

Everything lives in `~/.claude/state/slot/` (override with `SLOT_STATE_DIR`): the queues, seat
locks, the named locks (`locks/`, events in `locks.jsonl`), the job log `log.jsonl`, metrics and the
guard log. Kill switches: `echo 1 >
~/.claude/state/slot/light_max` (one light seat), `heavy_max` (one heavy seat, the default) and
`lowcpu_max` (see [Lowcpu lane](#lowcpu-lane); 0 turns the lane off).
Details in `slot --help` under STATE LAYOUT.

## Running the tests

```
plugins/slot/tests/run-slot-tests.sh            # the whole suite, about 1.5 minutes (two processes at once)
SLOT_TEST_JOBS=1 plugins/slot/tests/run-slot-tests.sh   # one process, about 3 minutes
SLOT_TEST_TMPDIR=/some/scratch plugins/slot/tests/run-slot-tests.sh
plugins/slot/tests/run-slot-tests.sh /path/to/another/slot
```

The suites use their own temporary state folders and never touch the real queue. They mostly
sleep, start no containers and need nothing beyond the standard library (and `perl`, used by the
job scripts to print timestamps). Run them directly, not through `slot run`. They clear
`CLAUDE_PID` and `CLAUDE_CODE_SESSION_ID`, because a session's variables change the session tags
some tests check. A few tests only run on macOS or only on Linux and are skipped elsewhere.

Many tests load `bin/slot` as a module and call its functions directly, because that takes
milliseconds where starting real `slot run` wrappers takes seconds. The queue-decision tests (the
`*Unit` classes, through `tests/slot_inproc.py`) depend on `read_queue`, `heavy_decision`,
`light_decision` and `build_status`, and on the fields `make_ticket` and `new_holder` write. When
a change renames one of these functions, changes its arguments or moves its logic, update those
tests in the same change: a run of failures there after a refactor is expected, not a bug. The
end-to-end tests that start real wrappers still check the behaviour as a whole.

CI runs the suite on Ubuntu (Python 3.10, 3.12, 3.14 and 3.15, plus 3.9 in the official `python:3.9` image)
for every push and pull request, and on macOS for pushes to `main` and manual runs.

## Releasing a change

Installed copies only update when `version` in `plugins/slot/.claude-plugin/plugin.json` changes.
Raise it in the same commit as any change to the plugin's shipped files (everything under
`plugins/slot/` except `tests/`): a patch bump (0.1.0 → 0.1.1) for fixes, a minor bump for new
behaviour. CI's `version` job fails when shipped files change and the version does not.

Also raise `HOOK_REV` in `bin/slot` when the change alters what the hooks do through `bin/slot`
(the guard's lane choice, the browser lock's lock logic). Open sessions keep running the hooks of
the version they started with, and `slot status` asks them to restart only when the hook files or
`HOOK_REV` differ.

## Author

Henzo Gomes

## License

MIT. See [LICENSE](LICENSE).
