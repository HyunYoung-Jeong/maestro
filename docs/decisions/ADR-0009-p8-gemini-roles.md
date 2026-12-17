# ADR-0009: P8 Gemini roles (Neon, Carbon, Hydrogen)

- Status: accepted
- Date: 2026-12-17
- Scope: IMPLEMENTATION_PLAN §7.2 row P8. Builds on ADR-0002 (agy rules), ADR-0006 (effort_map), ADR-0007 (questions, reporting) and ADR-0008 (isolation).

## agy 1.5.32
1. Re-measured after the auto-update from 1.5.31: no change to the flags Maestro uses. `agy models` lists `gemini-4-{neon,hydrogen}-{low,medium,high,xhigh}` and `gemini-4-carbon-{low,medium,high}` (Carbon has no xhigh, so internal `extra` is `unsupported`).
2. Without OS isolation agy reads files anywhere (real canary leaked). Under the ADR-0008 profile with default writes (like Claude) it reads only its own packet and still returns structured output. agy reviewers and specialists therefore run under `os` isolation; the earlier `isolation_unavailable` refusal is removed.
3. Every specialist call runs in a fresh packet dir in the system temp dir (not `$TMPDIR`), never inside the project. agy loads and obeys project instruction files, so packet inputs exclude instruction-file names (compared after NFC + casefold) and secrets (redacted per string before serialisation, JSON escapes decoded before scanning).

## Roles and jobs
4. A job kind fixes its role: `advice` and `document` → Carbon (strategic_advisor, academic_writer), `ops` → Hydrogen (operations_assistant). Neon is chief_orchestrator (question classification) and human_interface (report drafts). A submission cannot pick a model.
5. Specialist jobs run synchronously in the CLI process, count toward `max_real_calls`, and are claimed (`running`, with a frozen lease) before the call so concurrent submits never both call. `[specialists.timeout_seconds] <kind>` sets per-kind timeouts (Carbon advice and document default 900 s; real Carbon used up to ~29k output tokens at effort low). agy `print_timeout` is recorded as `timeout`.

## Model output is advisory
6. **Questions.** A document or delegate route resolves a question only by choosing one of the asker's own options (`choice`); free text only explains. Each cited ref needs a verbatim quote (≥ 20 characters) found in that section; refs that disagree send the question to a person. Cited decisions must be committed, in this run or project scope, for this task or global, and in the history of the run's branch. **Accepted gap:** whether the chosen option is what the quotes say is semantic; the decision record shows both for a person to audit.
7. **Options.** The runtime assigns option ids (A, B, C…). Model-proposed options carry no effects and no aliases, and never replace or remove the asker's. A question whose options carry any effect goes to a person.
8. **Report and ops drafts** use placeholders: `{path.to.value}` renders as the recorded value with its runtime-owned label (e.g. "0 validations"); `{id:Q-2}` must name a known id. Dates and the version come only from `{report.period_start}`, `{report.period_end}`, `{report.generated_at}`, `{runtime.version}`. Any literal digit, URL, `scheme://` or local path in the text, or a placeholder touching letters, digits or signs, refuses the draft: a report falls back to the runtime's template text, an ops job is blocked. (Real agy output added `file://` links to its packet and quoted key names, which is why.)
9. **Claims.** Every claim cites an input ref with its exact sha256 and a section that resolves in that input (JSON path, CommonMark heading or line range); a citation may be written as `ref` or `ref#section`. A claim's location must resolve in the generated output. Advice option ids are unique and the recommendation names one of them.

## Fallback
10. A fallback needs an approval bound to the concrete (adapter, model_id, effort) resolved when it was given: either `[routing] preapproved_fallbacks` (pinned at submit) for a role marked `preapproved_low_risk`, or a run decision `approve_fallbacks`. A remapped ref voids it; a repeated approval re-binds and is recorded. At most one fallback runs per job, enforced in the reservation transaction. `max_attempts_per_job` is an int from 1 to 3.

## Document gate
11. A required document needs exactly two reviews (Claude and Codex) whose actual adapters, read from their invocation rows, differ from each other and from the writer's. The gate key is the hashes of the document, `claims.json` and the evidence set; any change makes it stale. Reviews are insert-only, one row per attempt, and a blocking result stays blocking for that content. `required` and the reviewer list are sticky. A required document blocks `done`, including while it is still being written.

## Concurrency and state
12. Every reservation (primary, fallback, reviewer) runs in one `BEGIN IMMEDIATE` transaction that also checks the run hasn't ended (report drafts excepted), the attempt count and the single fallback.
13. State DBs carry `PRAGMA user_version = 1`. A DB with another version fails with `schema_outdated` ("recreate .maestro state"); there is no migration before alpha.

## Verification (real)
- Real probe `scripts/step0/probe_p8.py` (canary project in the system temp dir, no lead calls, hard stop at 14 calls): Neon document and human routes, Neon report draft, Carbon advice, Carbon document, the Claude + Codex gate, Hydrogen ops, the Hydrogen → Neon fallback, and an agy seatbelt canary. See `docs/TEST_RESULTS.md` for the runs.
- Observed agy flakiness, not caused by Maestro: a sign-in lapse (agy waited for an interactive login and failed), a model list that failed to load ("model … is not recognized"), and a 5-minute timeout on a short Hydrogen answer. Each recovered on retry.

## Process
Codex reviewed P8 twice: 36 findings, then a check of those fixes (16 partial, 1 unfixed, 15 new). All are fixed with regression tests except the accepted semantic gap above and the ADR-0008 default-allow sandbox.

## Amendment (2026-12-17): final review round
A third Codex check found no high-severity issues; its edge cases are fixed with regression tests in `tests/test_p8_final_fixes.py`:
- Drafts: Unicode digits and numerals are refused, text is NFKC-normalised, the whole minus/hyphen class counts as a sign, and the fully rendered text gets the link and path check too.
- Markdown sections: a fence closes only on a bare fence line; multi-line setext titles count; ATX headings are parsed in linear time.
- A question's task scope follows only delegations under the current plan; unrecorded workers are refused.
- The secret scan also reads the fully escape-decoded text. Inherited timeouts must be finite.
- A job's call timeout is frozen on its claim row and its lease derives from it (state schema version 2).
- A failure before any model call rolls the job claim back, so it never blocks completion.
- The classifier's recommendation follows the runtime option renumbering, or is dropped. Parking does not depend on the review policy. Repeated approvals re-bind each fallback on its own and record skipped ones.
- The adapter-independence check uses only the latest review per reviewer.

**Accepted limits:**
- A placeholder's runtime label can still sit in a misleading sentence; a person reads the rendered report.
- Literal dates and versions in drafts are refused by design; use the runtime placeholders.
- No state migration before alpha; older `.maestro` state fails with `schema_outdated` and must be recreated.
- A blocking document review that lands after the run reached `done` is recorded and turns the gate `failed`, but the run stays `done` (terminal states never reopen). Making completion wait for in-flight reviews is deferred.
