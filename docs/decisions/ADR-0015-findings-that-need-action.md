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
