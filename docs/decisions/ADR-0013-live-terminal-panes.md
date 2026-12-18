# ADR-0013: Live terminal panes (`maestro tail`)

Status: accepted (2026-12-18)

## Context
`maestro start` opened four tmux panes, but the two lead panes were empty shells: `drive` runs every
model call headless, and Claude's `-p --output-format json` writes nothing until the call ends. The
user wants to watch the agents work. Interactive controllers (each lead's own TUI in a pane) remain
**unverified** (ADR-0002): the TUIs give no machine-readable end of turn, and the headless path
carries the isolation, scope and budget checks.

## Decision
1. **Claude streams.** The Claude adapter uses `-p --output-format stream-json --verbose`. Verified on
   claude 2.1.352 with canary calls: without `--verbose`, `-p` with stream-json exits 1 ("requires
   --verbose") before any model call; with it, stdout is one JSON event per line (`system/init`,
   `assistant`, `user`, `rate_limit_event`, `result`), and the last line is the same `result` object as
   json mode, including `structured_output` with `--json-schema`, `is_error`, `total_cost_usd`,
   `modelUsage` and `session_id`. The adapter reads that line; a stream without one is a failure, as
   before. Codex already streams (`exec --json`).
2. **Attempts name their adapter.** Each call writes an `adapter` file beside its `prompt.txt` and
   `stdout` under `.maestro/runs/<run>/**/attempts/<attempt>/`.
3. **`maestro tail RUN --adapter claude|codex|antigravity [--once]`** follows that adapter's attempts in
   the run, oldest first, switching to each new attempt with a header (`lead T-1`, `review T-1 R-1
   initial`), one short redacted line per event. It is read-only and stops when the run reaches a
   terminal state; it keeps following a run waiting on a decision, since that run can resume.
4. **`maestro start --run RUN`** puts `tail … --adapter claude` and `tail … --adapter codex` in the two
   former lead panes. Panes follow providers, not roles, so they show lead and review calls alike.
   Opening the session still never starts a call; the status pane prints the `drive` command.

## Consequences
- Real: a `demo --real` run (Claude lead, Codex review, done in one round) streamed both providers'
  events into `tail` live, one to two seconds apart.
- Not covered: Gemini (agy) output is shown as raw lines; interactive controllers stay unverified.
- A demo repository under `~/.claude/` makes Claude Code refuse every edit as a sensitive path: run
  real tests from a normal folder.

## Amendment (2026-12-18): one window per run
`start --run` on an existing session used to re-attach panes that still followed the previous run.
Killing and recreating the session would also kill a `drive` running in it, so each run now gets its
own window, named by its run id (`main` without one): `start --run NEW` adds NEW's window with the four
panes and selects it; earlier windows and their processes are left alone; starting an existing run's
window again only selects it. Run from inside tmux, `start` does not attach (the window switch is
enough). Added tmux 3.8a commands, checked against `man tmux`: `new-session -n`, `new-window -d -t
<session>: -n -P -F` (an empty window part takes the next free index), `list-windows -t -F
'#{window_name}'`, and `select-window -t <session>:=<name>` (exact name match). A name given at
creation turns off automatic renaming for that window. Real: a test on a private tmux socket.
