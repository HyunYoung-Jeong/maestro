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

## Amendments after the P6 independent review (same day)
The Codex review found 30 issues (28 high); all were reproduced and fixed with regression tests. The two open items above are now decided.
- **Workers:** an open required question on any task id, worker ids included, blocks `done`.
- **Supersession:** on a spec or plan version change, questions from older versions become `superseded`; they stop blocking and late answers to them are reported as stale.
- **Resume keys** are `<run_id>:<decision_id>:<task_id>`. Replaying a committed answer still consumes pending resumes, and an applied answer re-evaluates completion in any active state.
- **Thread identity** = versions, scope, issue, candidate, owning lead and option set. A question never merges into an answered, cancelled or superseded thread. A question asked with no candidate is stale once a candidate exists.
- **Transactions:** every validity check (run, plan, candidate, cited decisions) re-runs inside the transaction that writes. A change during classification gives `unclassified`.
- **Citations:** the stored decision content is hashed and must match both the recorded and the cited sha256. The runtime detects conflicts itself (same scope, different decision); the classifier's flag can only add caution. A delegate route needs an existing `delegated_decisions.N`, and delegate answers re-verify their citations.
- **Options:** any change bumps `option_version`; ids are unique; aliases are a list of strings of at least 2 characters.
- **Checkpoints:** a question asked with `"checkpoint": true` links to the park (`park_seq`); a park for another reason resolves only through a linked answer. A `responding` run or live review jobs count as runnable work, so the run doesn't park.
- **Slack inbox:** only `type=message` events with no subtype and no `edited` field are replies. Buttons with `is_bot` or a `bot_id` are rejected. A button must match the ts and `option_version` of a sent question message. Malformed events are marked `invalid` and processing continues.
- **Slack outbox:** items are claimed (`pending → sending`) before posting. A `sending` item older than a 600 s lease becomes `unknown` and is reconciled by key before any repost, so a second bridge can't take over an item that is still being posted. Cancel removes only pending question and re-ask items; stale/ack replies are still sent.
- **Redaction:** `SECRET_PATTERNS` removes the whole PEM block (to the end of the text if there's no END line), for packets too.
- **CLI:** `decide` reads its input once; `watch` prints the terminal event before exiting; `start` accepts only a run id matching `r-[0-9a-f]{12}` and shell-quotes everything it types into panes.
- **Schema:** these columns and states reach new databases only (no migration in pre-alpha). Recreate any `.maestro/` state made before this change.
