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
   `.pypirc`, `.config/gcloud`, `.azure` (those that exist).
2. Each provider is denied the other's settings: Codex reviewers `~/.claude` and `~/.claude.json`;
   Claude reviewers `~/.codex`. A headless Codex reviewer (temp `CODEX_HOME`) is denied `~/.codex`
   except `auth.json`.
3. An interactive Codex reviewer keeps the human's `~/.codex` (readable, writable for sessions, logs
   and state), but writes to what steers later sessions are denied: `AGENTS.md`, `AGENTS.override.md`,
   `config.toml`, `rules/`, `skills/`, `plugins/`, `prompts/`, `hooks`, `hooks.json` (under
   `$CODEX_HOME` when set).

## Why not a temp CODEX_HOME for the interactive reviewer
Probed on codex-cli 0.177.4: with a fresh home the TUI starts signed in and asks no folder trust in a
non-git packet dir, but under the seatbelt it fails to start: first its state database cannot migrate,
and with that worked around its app server needs `ps`, which the seatbelt refuses ("failed to invoke ps
... Operation not permitted"). With the human's own home the app server is already set up.

## Still open
- The network stays reachable: the CLIs need their APIs. A reviewer can still send what it can read.
- An interactive Codex reviewer can read the human's `~/.codex` (its own settings, which may hold
  tokens for configured tools) and its sessions are recorded there.
- The denial list is a list: credentials elsewhere stay readable.
- The reviewer can still write its own turn-done signal; that is no stronger than replying with no
  findings, which an injected reviewer can do anyway.

## Evidence
Real probes (canaries only) in `docs/TEST_RESULTS.md`; real-seatbelt tests on a stand-in home in
`tests/test_sandbox.py`.
