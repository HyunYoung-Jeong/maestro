# ADR-0007: P6 human-in-the-loop choices

- Status: accepted (provisional where marked)
- Date: 2026-12-16
- Scope: question box, fake Slack bridge, reporting, `watch`, `cancel`, `start` (IMPLEMENTATION_PLAN §7.2)

## Decisions
1. **Questions.** `Q-n` per run, never reusing brief clarification ids. Questions with the same brief/plan version, `scope` and `issue` merge into one thread that keeps every asker and blocked task. `route` (document | delegate | human | unclassified) is the classification; `resolution_source` is set only on resolution.
2. **Classification** goes through the adapter layer (`chief_orchestrator`, FakeAdapter scenario). Real mode returns `unclassified` with no call until P8. Input is redacted with `packets.SECRET_PATTERNS`.
3. **Runtime-verified citations.** A document/delegate route is accepted only if every cited ref is the current brief version with an existing section, or a committed, active, unsuperseded decision with a matching sha256. A delegate route must cite a `delegated_decisions.N` entry. Anything else goes to a person.
4. **One apply path** (`questions.apply_answer`) for terminal (`decide --question`) and Slack. Answer-key dedup returns the first committed result. Validity: run not finished, question open, brief/plan/lead/candidate/option version unchanged; otherwise `stale` and reported back. One transaction writes `decisions/Q-n.json`, the decision row, the question state and one resume row per (decision, task). `hold` keeps the question open.
5. **Resume keys** are `<decision_id>:<task_id>`, consumed exactly once; a task blocked by another open question keeps waiting. The run parks in `needs_decision` (reason `open_questions`) only when every plan task is blocked, a person must answer, and no review job is queued or running.
6. **Slack (fake).** Durable inbox (dedup by `event_id`, or by user + message ts + `action_id` + `action_ts`), ACK after persisting. Only the configured workspace, DM channel and approver count; bots, edits and deletes never decide. Approver config is a local JSON file outside the project (`[slack] approver_config`); a path inside the project is refused. Outbox keys `<project>:<run>:<Q>:ask:v<n>`, `:ack`, `:reask:<id>`, `report:<run>:<key>`; an unknown post outcome is reconciled by key before resending. Exact option id/label/alias matches decide; ambiguous or conditional replies get a confirmation request. The real transport (`SlackTransport`) is a stub — **unverified**.
7. **Reporting.** `[reporting] interval_minutes` (default 60), one report per (run, interval key) and only when something changed; poll/message events don't count. Missed intervals merge; `final` is immediate; cancelled runs stop; `flow report` doesn't move the cursor. No scheduler calls `tick` yet — **provisional** until a daemon exists.
8. **`cancel`** ends open questions, pending resumes and unsent outbox items, so later answers apply 0 times.
9. **`start`.** Session `maestro-<basename>-<hash of git common dir>`. Only tmux 3.8a commands checked against `man tmux`: `-L`, `has-session`, `new-session -d -s -P -F`, `split-window -h/-v -t -P -F`, `select-layout tiled`, `send-keys`, `attach`. Panes are targeted by id. The iTerm2 `tmux -CC` GUI is **unverified**.
10. **Exit codes / output.** `watch` prints plain text lines (an exception to the one-JSON-object CLI rule). `decide --question` now answers a registered question; `--scope project` keeps the old commit path.

## Open (for the human)
- Worker-level task ids (e.g. `W-1`) wait but never park the run, since there's no worker table yet.
- After a spec/plan change, old-version questions stay `open` (answers are rejected as stale) instead of being marked superseded.
