# ADR-0015: Which findings need action; failed checks go back to the lead

- Status: accepted (2026-12-19, by the human, after the independent Gemini review of v0.4.2)
- Context: findings F-03, F-07, F-08 and F-13 of that review (`docs/report-gemini.md`, not committed).

## Decisions
1. **A finding needs action** (an answer, a fix round, a place in the next lead prompt) only if its
   severity is `blocking` or `major` and it is not retracted. `minor` findings stay in the results,
   reports and metrics, and may be answered, but never force a fix round on their own.
2. **Retraction.** A later phase of the same round judges earlier records: `reveal` its own slot's,
   `reconciliation` every slot's. The latest phase that judged a finding decides; the finding is
   retracted only if every verdict of that phase says `retracted`. `confirmed`, `context_missing`
   and `needs_evidence` keep it open.
3. **Failed checks.** In single-lead modes, a candidate whose registered checks fail owes the lead
   one more call; its prompt carries a `CHECKS` finding with the failed checks and their log tails.
   `drive` loops back to the lead while each task has at most `max_review_rounds` failed
   validations, then stops with `checks_not_passed` as before. A check that could not run, or a
   modified tree, is not the lead's to fix. Mode C keeps its ready-record path.
4. **A lead that commits its own in-scope work** is accepted: the runtime records `lead_committed`
   with `committed_by: lead` instead of `lead_no_changes`. Scope is checked over the committed
   changes as before. Prompts still tell leads not to commit.

## Consequences
- A minor-only round now finishes the run; previously it parked at `review_budget_exhausted` when
  the round cap was spent.
- Each fix call after failed checks is a real call and counts toward `max_real_calls`.
- The lead slot formula is 1 + review rounds with findings that need action + failed validations.

## Amendment (2026-12-19, after the Codex review of the branch)
- **Answers wait for final verdicts.** `respond` refuses (`results_not_ready`) while the run is still
  `reviewing` the current round: a later phase may retract or reopen a finding, so the set of required
  answers is not final. `_evaluate` also refuses completion while any open finding lacks an answer.
- **Fix calls after failed checks are capped wherever the lead is called**, including a rerun of `drive`
  (`lead_implement` refuses with `checks_not_passed` past `max_review_rounds` failed validations).
  `drive` loops back only when a fix call is actually owed, so checks the lead cannot fix (a missing tool,
  no registered check, a modified tree) stop at once. A failed validation is recorded in the same
  transaction as the move back to `implementing`; only validations of the current plan's submission count.
- **Check output is untrusted.** The log tail in the `CHECKS` finding is withheld if it matches a secret
  pattern or a configured canary, or if the log is not the runtime's own file.
- **A lead's own commit counts only if it changes the tree**; an empty or message-only commit is still
  `lead_no_changes`.
- **Upgrading with runs in flight.** The lead slot formula changed, so a run started on 0.4.2 or earlier
  that already had a minor-only or retracted-only round may compute a different slot. Finish or cancel
  runs in progress before upgrading. Interactive attempts started before this change carry no
  controller marker, so `resume --restart` treats them like headless ones (it waits out the launch grace).
- **Second Codex pass.** Answers wait until every planned phase after the job's own has a result, in any
  run state (an interrupted or parked reconciliation is not final either). Failed validations are counted
  by the plan's event window (from its submit), and only fully fixable ones count: a failed registered
  check with no check that could not run and no modified tree; the latest validation must itself qualify.
  The fix-call cap is checked again inside the lead reservation's transaction. Check logs carry their
  digest; evidence is used only if the bytes still match and the whole log (not only its tail) has no
  secret or canary.
