# ADR-0014: Interactive controller and the studio window

Status: accepted (2026-12-19)

## Context
`start` (ADR-0013) shows each provider's headless calls as text lines. The human wants to see the
real apps at work: Claude Code, Codex and Antigravity (agy) each in its own tmux pane, the way they
look when used by hand. The plan schema already has `controller: interactive | headless` per task;
until now only `headless` was implemented (ADR-0002 listed interactive as **unverified** because the
apps give no machine-readable end of turn).

## Probes (real, canary prompts, private tmux socket; claude 2.1.352, codex-cli 0.177.4, agy 1.6.0, tmux 3.8a)
- **Claude Code app.** `claude --session-id <uuid> --model M --effort E --permission-mode acceptEdits
  --settings '{"hooks":{"Stop":[...command...]}}' "<message>"` starts a session with that first
  message. The Stop hook gets JSON on stdin with `session_id`, `transcript_path`, `cwd`,
  `hook_event_name: "Stop"` and `last_assistant_message`, once per finished turn. Text typed into the
  pane with `send-keys -l` and then `Enter` is a second turn in the same session (second Stop).
  `--safe-mode` and `--bare` disable hooks, so the Stop hook never fires under them;
  `--setting-sources project --strict-mcp-config --disable-slash-commands --tools ...` keeps the hook
  and keeps the user's own settings and MCP servers out. `--max-budget-usd` works only with `-p`.
  The first start in a folder asks whether to trust it (default answer: exit); subfolders inherit,
  but not across a git repository root: each new repository asks again.
- **Codex app.** `codex -m M -c model_reasoning_effort=E -s workspace-write -a never -c
  'notify=["prog",...]' "<message>"` runs the turn; the notify program gets JSON as its last
  argument with `type: agent-turn-complete`, `thread-id`, `turn-id`, `input-messages` and
  `last-assistant-message`. A separate title-generation turn also notifies, so the turn is the one
  whose `input-messages` holds exactly the message sent (see the amendment). Typed follow-ups stay in the same thread. `-c notify=...` replaces
  the user's own `notify` for that session only. Trust prompt once per folder; subfolders inherit.
  The `exec`-only isolation flags (`--ignore-user-config`, `--ignore-rules`, `--ephemeral`) do not
  exist for the app.
- **agy app.** `agy --model M --mode accept-edits [-i "<prompt>"]` runs interactively, reads the
  folder's `AGENTS.md` by itself, and asks the human before every shell command (run once, allow
  similar commands for the conversation, persist, or cancel). Its first run shows terms and a
  data-sharing choice, which only the human answers.

## Decision
1. **The studio.** `maestro start --studio [--drive RUN_ID]` opens a `studio` window in the
   repository's tmux session with four panes: **conductor** (agy, started without a prompt), **claude**
   and **codex** (where interactive tasks run the real apps) and **console** (where `drive` runs).
   Pane ids are recorded in `.maestro/studio.json`; a studio whose recorded panes are gone is
   refused with the command that closes it. Opening it starts no model call; `--drive` types
   `drive RUN_ID` into the console, the only work it starts.
2. **The conductor is agy, guided by `AGENTS.md`.** It works out the request, brief and plan with the
   human, runs `./dev/flow` commands (each one approved by the human in agy's own prompt) and starts
   `drive` in the console. It does not answer run questions for the human.
3. **Interactive leads.** A real `claude`/`codex` task with `controller: interactive` runs its lead in
   the provider's studio pane: `respawn-pane -k` starts the app in the worktree with a one-line
   message pointing at the prompt file; the same task's later rounds are typed into the running app.
   The end of a turn is the Stop hook (Claude) or the notify program (Codex), appended as JSON lines
   to the launching attempt's `stdout`. The result goes through the same scope check, commit,
   validation and review as a headless lead. If the app exits mid-turn the call fails as `aborted`.
4. **Interactive reviews.** A review job of an interactive task runs the reviewer's app in its packet
   dir, under the same OS sandbox as a headless reviewer (ADR-0008), with Claude limited to
   `Read,Grep,Glob` and Codex inside the profile with its own sandbox off (as headless). Packets of
   interactive reviews live in the system temp dir's `maestro-studio/` folder, so folder trust is asked
   once. The findings are the JSON object in the app's last message; if there is none, one typed
   follow-up asks again; the schema, duplicate-id and verdict checks are unchanged.
5. **One app per pane at a time.** A per-pane lock (`.maestro/studio/<provider>.lock`) makes a second
   job wait instead of replacing an app that is mid-turn. A review replaces the pane's lead app when
   it starts, so a later lead round of that task starts a fresh session.
6. **Limits.** The app runs with the human's own CLI setup (sign-in, folder trust, Codex config),
   not the isolated homes of headless calls. Claude's per-call dollar cap is `-p`-only, so interactive
   calls are limited by `[review] interactive_timeout_seconds` (default 1800) plus the run's existing
   real-call and round caps. Usage and cost are not reported (`usage_reason` says so). A timed-out
   turn leaves the app open for the human.

## Consequences
- Headless stays the default and is unchanged; existing plans and runs behave as before.
- Interactive runs are less isolated than headless ones (user config, no per-call dollar cap); the
  plan opts in per task.
- Codex app turns that land without the marker (a human typing into the pane) do not end a Maestro
  turn; Claude turns are matched by session id, so a human's own turn in a lead pane does end it.
- Verified only on this Mac with the versions above; the stub-app tests cover the control flow.

## Amendment (2026-12-19): matching Codex turns
In a real run (canary demo, Claude lead, Codex reviewer), Codex's title-generation turn quoted the
whole user prompt in its own `input-messages`, marker included, so a marker substring match took the
title reply (`{"title": ...}`) as the review. The turn is now the one with an input message equal to
the message Maestro sent; the marker only keeps those messages unique. The same run showed that Claude
asks for folder trust once per git repository, even inside an already trusted folder.

## Amendment (2026-12-19): menus in an app pane, and asking for trust up front
- **Menus.** After a real conductor run, Codex showed a rate-limit "switch model?" menu in its pane;
  a probe also showed its "update available" menu. Text typed into the pane while such a menu is open
  answers it instead of reaching the app. Before typing a follow-up, the runtime now reads the pane and,
  while its last lines show a menu footer (`enter to confirm`, `enter select`, `enter continue`, `esc to
  cancel`, `esc back`, `esc skip`), tells the human and waits, within the call's timeout. Launches are
  not affected: the first message is an argument.
- **Trust up front.** `start --studio` starts Claude Code and Codex idle (no prompt, so no model call)
  in their panes at the project root. A new repository's trust prompt (Claude asks once per repository;
  Codex once per folder, its worktrees included) then appears when the studio opens, while the human is
  there, instead of holding up the first run's call. A run replaces the idle app. The reviewer folder
  (`maestro-studio/` in the system temp dir) still asks once per machine. Trust is never answered by the
  runtime: skipping the prompt (for example by editing the apps' trust settings) would remove a decision
  that belongs to the human.

## Amendment (2026-12-19): usage limits, and parallel mode
- **Usage limits.** In a real fix-loop test Codex stopped mid-turn with "You've hit your usage limit ...
  try again at <time>" and never ended the turn, so the call would have waited for the full interactive
  timeout. The runtime now reads the pane every 5 s during a turn and fails the call as `aborted` with
  that line when it appears (text seen on codex-cli 0.177.4; Claude's wording is not yet observed). The
  trust hint now also recognizes Claude's "Trust this repository?".
- **Parallel mode (stub-tested).** Panes belong to providers, so a review replaces that provider's lead
  app: in mode C, T-1's fix round starts a fresh Claude session because Claude's review of T-2 ran in
  the claude pane meanwhile. Turns stay whole (pane lock) and the run finishes; only the continuity of
  the lead's conversation is lost. One pane per task would keep it, at the cost of a larger studio.

## Amendment (2026-12-20): the real fix loop
The first real interactive fix loop (codex-cli 0.177.4, Claude Code 2.1.353) found four things, all fixed:
- **A typed message must be submitted, not pasted.** Codex takes text and an Enter that arrive together as a paste, where Enter is a new line: the round-2 message sat in its input box until the timeout. Maestro now pauses before Enter and presses it again while the message's marker is still on screen and the app shows no running turn (at most three times; it stops once the turn has ended).
- **A Claude reviewer reads its prompt in its packet dir.** Claude Code 2.1.353 asks about every new `--add-dir` directory, and each review has a new attempt dir. The reviewer's prompt is now copied into its packet dir (its working dir), and the reviewer gets no `--add-dir`.
- **Reviewer folder trust is asked once, for `maestro-studio/` itself.** Claude's prompt for a review folder trusts only that folder. Trusting the parent (`cd <temp>/maestro-studio && claude`) once covers every later review folder (seen in the real run). The trust hint now says so.
- **Background review notes reach the human.** A review runs in a worker; its notes (a trust prompt, a menu) went only to its log. `drive` now relays the worker's `[maestro]` lines while it waits.

## Amendment (2026-12-20): guarded submit, prompt-copy provenance, relayed notes
An external review (virtual clock, fake pane, no real keys) found that the submit fix pressed its first Enter without looking, and checked the current turn's end only after its retries. Fixed (stub/fake-tested, not yet seen in a real app):
- **Every Enter is guarded, the first one too.** Right before each Enter the runtime checks: time left; the same app still running in the same pane (exit signal and pane start command); no end of THIS message's turn in the signal file (Claude's Stop for its session, Codex's turn whose input is exactly the message: a title turn or an earlier turn does not count); no usage-limit line; no menu (it tells the human once and waits, never chooses an option). A menu the human dismisses lets the waiting message go.
- **Only a message provably in the input box gets an Enter.** Its marker must end a line near the bottom (rejoined across a narrow pane's wraps and Claude's box borders) with only footer lines under it: no prompt line, no output line, nothing typed after the marker. When the screen cannot prove that (before the first Enter, or after one when a prompt line with text sits under the message and no turn runs), no key is sent and the human is told to press Enter themselves. Known ceiling: an app that shows typed text as a placeholder (for example a collapsed paste) is never provable, so it waits for the human; Maestro's typed messages are one short line.
- **The pause between text and Enter stays** (a regression test pins it).
- **The Claude reviewer's prompt copy** (`.maestro-prompt.txt*` in its packet dir) is not in the packet manifest, because it is not reviewed content. Its path, source prompt file and sha256 are recorded in the invocation result (`extra.prompt_copy`).
- **Relayed review notes survive a `drive` restart.** The count of `[maestro]` lines already relayed from a review worker's log is kept beside it (`worker.log.relayed`; the log is append-only), so a restarted drive neither repeats a note nor skips a new one.
