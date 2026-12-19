# ADR-0017: Reviewer sandbox: credential folders, the other provider's settings, and ~/.codex

- Status: accepted (2026-12-19, step 4 of the fixes after the independent Gemini review of v0.4.2,
  findings F-04 and F-01)

## Context
The reviewer profile (ADR-0008) allowed everything by default and denied only the project, the run dir
and other packets. A Codex reviewer runs with Codex's own sandbox off (`-s danger-full-access`, because
it cannot start inside the seatbelt), so a prompt injection in a reviewed candidate could read `~/.ssh`
and the like and send it out. An interactive Codex reviewer could also write the human's real
`~/.codex` (for example `AGENTS.md` or `config.toml`), steering later sessions.

## Decisions
1. Every reviewer and specialist profile also denies common credential locations under the home dir:
   `.ssh`, `.aws`, `.gnupg`, `.netrc`, `.git-credentials`, `.config/gh`, `.docker`, `.kube`, `.npmrc`,
   `.pypirc`, `.config/gcloud`, `.azure`, whether or not they exist yet (one made later is denied too).
2. Each provider is denied the other's settings: Codex reviewers `~/.claude` and `~/.claude.json`;
   Claude reviewers `~/.codex`. A headless Codex reviewer (temp `CODEX_HOME`) is denied `~/.codex`
   except `auth.json`.
3. An interactive Codex reviewer keeps the human's `~/.codex` (readable, writable for sessions, logs
   and state), but writes to what later sessions load or run are denied (`sandbox.CODEX_STEERING`):
   `AGENTS.md`, `AGENTS.override.md`, `config.toml`, `rules/`, `skills/`, `plugins/`, `prompts/`, hooks,
   memories (the database and its log; its SQLite index file stays writable because a reader needs it),
   goals, `plans/`, `packages/`, `vendor_imports/`, `node_repl/repl`, `computer-use/`,
   `code-review-plugin/`, `browser/`, `worktrees/` (under `$CODEX_HOME` when set; the app is launched
   with that same `CODEX_HOME`).

## Why not a temp CODEX_HOME for the interactive reviewer
Probed on codex-cli 0.177.4: with a fresh home the TUI starts signed in and asks no folder trust in a
non-git packet dir, but under the seatbelt it fails to start: first its state database cannot migrate,
and with that worked around its app server needs `ps`, which the seatbelt refuses ("failed to invoke ps
... Operation not permitted"). With the human's own home the app server is already set up.

## Why a denylist in ~/.codex, not an allowlist
An allowlist of the session files a working turn wrote (sessions, logs, state and queue databases,
caches, locks, temp files, the memories index) did not let codex-cli 0.177.4 start a thread under the
seatbelt ("Operation not permitted", no path given), and the needed write left no trace (no sandbox
denial in the system log; tracing needs root). A denylist leaves room for steering through something not
listed; the list covers what a later session is known to load or run.

## Tested bypasses
On a stand-in home with the real seatbelt (`tests/test_sandbox.py`): a credential folder that is a
symlink (and its target), a different-case path, a hard link to a protected file then written, a rename
or symlink onto a protected name, and a directory renamed into a protected place are all refused.

## Still open
- The network stays reachable: the CLIs need their APIs. A reviewer can still send what it can read.
- An interactive Codex reviewer can read the human's `~/.codex` (its own settings, which may hold
  tokens for configured tools), its sessions are recorded there, and anything in `~/.codex` not on the
  list stays writable. For the strongest isolation, review Codex work headless (temp `CODEX_HOME`).
- The denial list is a list: credentials elsewhere stay readable.
- The reviewer can still write its own turn-done signal; that is no stronger than replying with no
  findings, which an injected reviewer can do anyway.

## Evidence
Real probes (canaries only) in `docs/TEST_RESULTS.md`; real-seatbelt tests on a stand-in home in
`tests/test_sandbox.py`.
