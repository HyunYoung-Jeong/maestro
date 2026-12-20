# ADR-0019: Specialist jobs in the plan

- Status: accepted
- Date: 2026-12-20
- Scope: review P1-3. Amends ADR-0009, which required `plan.specialist_jobs` to be `[]`. The manual `flow specialists ID --submit FILE` command is unchanged.

## Decision
1. **Plan items.** `plan.specialist_jobs` items are `{job_id S-n, kind, purpose, depends_on, inputs, when, required, budget, reviewers?, output?}` (schema `plan-v3`). `kind` maps to the existing ADR-0009 roles: `advice` goes to Carbon strategic_advisor, `document` to Carbon academic_writer, `ops_report` to Hydrogen operations_assistant. Neon keeps its conductor roles (question classification, reports). An empty list is still valid.
2. **Validation at submit** (`spec.validate_plan`). Each job id appears once. `depends_on` names plan jobs or plan tasks; unknown ids, self-dependencies and cycles are rejected. A job may depend only on jobs of the same or an earlier stage. A `before_implementation` job cannot depend on a task. `inputs` are `brief`, `run:<artifact>`, `task:<T>` or `task:<T>:<path>`, and a cited task must be in `depends_on`. A document needs inputs, exactly the reviewers claude and codex, and a budget of at least 3 calls (one draft and two reviews).
3. **Stages.** `when` is one of `before_implementation`, `after_tasks`, `after_review`. `due_jobs(stage)` returns the jobs whose `when` is at or before that stage, whose dependencies are met and that can still make progress. A task dependency is met when the task's latest candidate passed its latest validation. A job dependency is met when that job is finished.
4. **Same machinery.** A plan job runs through `specialists.submit` and `gate`, using the same table, claim, packet dir outside the repo, hash-bound claims and the two-adapter document gate. The plan item fixes the request, and the request records its `plan_sha`. An unchanged item never calls a model again; a changed item, for example under a new plan version, starts a new revision.
5. **Repair loop with a budget.** `budget` caps the invocations under the job id: every revision's draft, its reviews and any fallback. A failed draft, a blocked ops draft, a failed gate or a stale gate starts a new revision while the budget covers another draft plus its reviews. The new revision gets the previous failure as `feedback`, and the blocking review files of the previous draft as extra inputs. A refusal before any call (secret, missing artifact, unconfigured model) is recorded once (`specialist_plan_job_refused`) and makes the job `exhausted`. A person has to fix it. The loop always stops: each step makes a call or ends the loop.
6. **Completion.** `required_pending` also lists required plan jobs that are not `finished`: never run, running, failed, exhausted, or a document not approved by both reviewers for exactly its current document, claims and evidence hashes. An optional job's failure never blocks `done`. Its row, its events and `plan_status` record the failure.
7. **Input `task:<T>`** is a runtime-built `evidence.json`: the task's latest candidate id and sha, plus that candidate's latest validation results. It is hashed like any other input, so a new candidate or a new validation makes a document gate citing it stale. Other documents are not affected.

## Accepted limits
- The budget is checked before each step. A fallback inside a step can go one call over.
- `brief` passes the whole frozen brief. Claims still cite a section of it.
- The plan item and a manual `--submit` with the same `S-n` share one row. A manual rerun replaces that row, and the plan job then starts a new revision because its `plan_sha` differs.
