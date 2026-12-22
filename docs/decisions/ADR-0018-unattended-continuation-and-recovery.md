# ADR-0018: Unattended continuation, run-time decisions in the lead's input, and recovery from failed checks

- Status: accepted
- Date: 2026-12-20
- Scope: review items P0-1 to P0-5 and P1-1, P1-2. Amends ADR-0007 (HITL), ADR-0008 (mode C), ADR-0010 (drive), ADR-0015 (responses). Specialist jobs in the plan are ADR-0019. The result report (P1-4) adds no decision: `metrics.write` writes `result.md` next to `metrics.json` from one DB snapshot.

## Decisions

### D1. Context the lead receives (P0-1)
- The lead prompt lists every brief clarification with its source (`user_relayed`, `user_verbatim`).
- A new mandatory L0 packet item, `run-decisions.json` (trust `user_decision`), carries every answered run-time question of the current brief version: question, answer, `human:terminal|slack` source, the frozen decision's hash, and the tasks it blocked. The prompt shows these under "Decisions made during this run".
- Topic filtering applies to non-mandatory handoffs, decisions and memory items. Documents tagged `topic: global` always pass. A `run:` tag naming another run is dropped (`other_run`), and so is a different `topic:` (`other_topic`). Untagged documents pass, as before. (Amended by ADR-0021: an untagged document now also has to be relevant to the task.)

### D2. A parked run asks its own question (P0-2)
- When a drive leaves a run in `needs_decision` for any reason except `open_questions`, it calls `questions.ensure_checkpoint`. That asks exactly one question per park, linked by `park_seq`, routed to a person (asker `runtime`; no classifier call). The options come from templates per reason: `extra_review_round`, `extra_real_calls`, `retry`, `uphold_findings`, `dismiss_findings`, `hold`, and for a failed integration one `fix_task` option per task.
- A check that cannot run (environment error) parks with `checks_environment_error`. A spent fix budget parks with `checks_fix_budget_exhausted`. A failed merged candidate in mode C parks with `integration_checks_failed`. These used to be bare stops that nobody was told about.

### D3. Continuations: an answer alone finishes the run (P0-2)
- Every applied decision inserts a `continuations` row in the same transaction (`autopilot.schedule`), one per decision. A redelivered or concurrent answer adds nothing.
- `autopilot.tick` runs from the Slack service loop (`serve(..., pilot=True)`), `flow autopilot`, or any scheduler. It starts one detached `_autodrive RUN` per runnable run. It never starts one while `drive.lock` is held or a drive is alive. A spawned drive that never adopted its rows is re-run after `SPAWN_GRACE_S`.
- Slack states are kept apart:
  - "답변 접수" is sent when the answer is stored.
  - "작업 재개" is sent once, by the drive, when real work starts: a lead call reserved or a review round started.
  - The final report is sent when the drive stops: done with SHA and the path to result.md, a new question, or a stop.
- A lead call whose result is unknown is never repeated automatically (`lead_call_in_flight` is unchanged).

### D4. `brief.open_questions` structure (P0-4)
- An item is either a string, which is required for all tasks, or `{id OQ-n, text, required, task_ids?, criteria?, options?}`.
- At submit, a required item becomes a runtime question (asker `brief`) that blocks its tasks before implementation. An optional item becomes an `open_question_noted` event. Unknown task ids are `invalid_plan`.
- A question already answered under the same brief version is not asked again when the plan is resubmitted. A new brief version asks it again.
- A Slack reply to a question without options is the verbatim answer. A question with options still needs a button or a matching label: ambiguous text is confirmed, never guessed.

### D5. Author responses (P0-5)
- Response statuses are `accepted` (will fix), `fixed`, `disputed`, `needs_user`. The drive's policy is `answer_accepted`.
- A finding counts as fixed only when a later candidate passed its checks and its own review completed the run. Completion emits `findings_fix_verified`, and result.md shows "verified on <sha>" or "not verified".
- A round whose open findings are all disputed owes no fix call. The dispute's grounds are passed to the next reviewers as author claims, at L1 and above, so they re-judge independently.
- `needs_user` parks the run. A person's `uphold_findings` turns these into accepted, and `dismiss_findings` drops them.

### D6. Mode C recovery and real parallel lead calls (P0-3, P1-1)
- A task whose own ready check failed owes one fix call to its own lead, counted in the task's lead slot and capped by `max_review_rounds`. The other task's ready record is reused, so its lead is not called again. Only that task's evidence reaches the fix prompt.
- A failed merged candidate asks a person who fixes it. The answer (`fix_task`) assigns one more call to that task's lead. The prompt carries the integration check log as `INTEGRATION-CHECKS`. The merge is redone and reviewed on its new SHA. A failed merge is never reviewed.
- Independent tasks' lead calls in one pass run in threads, each on its own SQLite connection. Worktrees are prepared serially first. Each pass records start and end offsets and `overlap` in a `lead_calls_window` event.

### D7. Runtime-managed workers (P1-2)
- A lead asks for up to 3 workers by writing `maestro-delegate.json` in its worktree. The runtime removes the file before the lead's scope check.
- Each worker is recorded with `integration.delegate`, so its scope must lie inside the parent's, and runs the `<lead>_worker` or `<lead>_research` role from models.yaml.
- A write worker:
  - works in its own worktree;
  - is committed by the runtime and checked with `worker_check`;
  - is merged into the parent (`--no-ff`) only when it passes. A held worker is never merged.
- A research worker runs in a detached scratch worktree. Only its `notes.md` is kept, frozen as `workers/<id>/notes.md`, and the scratch worktree is removed.
- Native sub-agents inside a lead CLI (Claude Code's Task tool, Codex's own delegation) remain invisible to the runtime. They count as the lead's call. Only these workers are observed, scoped and checked.

## Accepted limits
- The autopilot is polled (a tick). It needs a running `flow slack serve`, `flow autopilot` or a scheduler; there is no push.
- Parallel lead calls share one process. A real CLI's own concurrency limits still apply.
- Worker notes are kept and reported but not yet fed into the parent's next prompt.
- Topic filtering reads simple `topic:` and `run:` metadata lines. A document without them is judged by its words (ADR-0021).

## Amendment (2026-12-20): after the Codex review
- A detached drive gets no `*SLACK*` environment variables, since its checks run candidate code.
- A worker prompt goes through the packet secret and canary check. A worker call is reserved only while the run is still `implementing` under the same plan, and a worker is merged only then.
- `tick` consumes an answered question's pending resume itself, which covers a crash between the answer's commit and its resume.
- `tick` claims a run's continuations in one transaction before spawning, so two schedulers never both spawn. A drive adopts only rows that no live drive owns.
- Required open questions are also registered at every drive start (idempotent). More than 25 options is `invalid_brief`.
- A dismissal is recorded (`findings_dismissed`): those findings owe no fix in any later round. Stale inputs are judged after a ruling, so a dismissal never completes on changed inputs.
- A crash inside a parallel lead thread is `lead_thread_error`, never a silent success.
- A mode C ready record whose check could not run is re-run only after a person chose `retry`. Otherwise it is reused, as before.
- Only failed checks and blocked packets park a run. Any other reason a review did not start (e.g. another client's validation in progress) just ends this drive.

## Amendment (2026-12-21): real Slack checkpoint test
- **One "run finished" message.** The real test showed two completion messages: the autopilot's report (final SHA, `result.md`) and `reporting`'s final report. Whichever is enqueued first is the one sent. `reporting` still records its `final` report row and event, but enqueues no Slack item once the autopilot has reported the run `done`. The autopilot skips its message if `report:<run>:final` is already in the outbox. Regression test: `tests/test_acceptance_hitl.py::test_live_slack_finding_a_finished_run_is_announced_once`.
- **Run one `slack serve` and keep it running.** Each new Socket Mode session re-asks every open question in its thread (ADR-0011 D7). A loop that restarts `serve` every few seconds therefore posts a re-ask each time. `tests/test_slack_live_checkpoint.py` runs a single `maestro slack serve` process.

## Amendment (2026-12-22): a decision file answers the checkpoint too
- **Problem (since 0.5.0).** A park could be resolved two ways: answering its checkpoint question (`flow decide RUN --question Q --file`), or a run decision file (`flow decide RUN --file`). The file resolved the park but left the question open, and the question blocks every task, so the next drive stopped at `waiting_for_question` and the person had to decide twice.
- **Decision.** A run decision that resolves a park marks the open or held checkpoint question of that park (`park_seq`) `superseded`, with a `checkpoint_superseded` event. It stops blocking; a later answer to it (from Slack, for example) is stale and changes nothing, as for any superseded question. In mode C, a decision file recorded after a task's not-ready record counts like the `retry` option, so a check that could not run (a missing tool) runs again. A decision file when no park is open touches no question.
- **Not for parks that need their own answer.** `needs_user` (a ruling on findings), `compute_budget_exceeded` (an approval) and `integration_checks_failed` (which task fixes) keep their question: a decision file cannot carry that answer, and the question says how to give it. A decision naming a question (`--question`, project scope) supersedes only if that is the park's own open question. Resumes that waited only on the superseded question are consumed in the same step, once.
- Codex review (4 findings, all fixed with regression tests that fail on the reviewed version): the three points above, and project decisions (`decisions/run-*` with a question) counting as a retry in mode C.
- Tested: `tests/test_decide_file_checkpoint.py` (fake, 8 tests); through the real CLI in a template-derived project (fake models): environment error park, `flow decide --file`, the question superseded, the next drive `done`.
