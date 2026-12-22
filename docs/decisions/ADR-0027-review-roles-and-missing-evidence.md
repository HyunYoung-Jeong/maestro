# ADR-0027: Review roles, and missing evidence apart from defects

- Status: accepted (2026-12-23, requested by the human after a real run)
- Scope: reviewer prompts, the output contract of candidate reviews (`review-findings-v2`, `review-verdicts-v2`), what completes a run, one park reason. No new setting, run state, transition or model call; the state schema is unchanged.

## Problem
In a real research run every registered check passed, twice reproduced. The blind (L0) reviewer never gets check results by design (`evidence:checks.json`, `not_in_level`), but its prompt said "evidence/ holds the runtime's check results". It reported their absence as a `major` finding in both rounds. A finding could only mean "the candidate is wrong", so the drive accepted it, called the lead for something no lead can fix, and parked at `review_budget_exhausted`. The aware (L1) reviewer, which had the results, found nothing major.

## Decision
1. **Each level is told what it has.** Isolation is unchanged. An L0 prompt says that execution evidence, the author's claims and decisions were withheld on purpose, that the runtime runs the checks and another reviewer compares the results, and that their absence is no finding. It does not say whether the checks passed. It asks for the implementation, logic, counterexamples, test design and soundness of the verification method, and says that wrong verification logic, unsupported result claims and weak tests are still defects. From L1 on the prompt asks to compare `evidence/` with every criterion.
2. **A finding has a `kind`:** `defect` (the candidate is wrong) or `missing_evidence` (review material is missing). It is required in the schema. The runtime acts on this field, the slot's level and later verdicts, never on the words of a finding. A stored finding without a `kind` is a `defect`, as it was.
3. **Only defects go to the lead** (answers, fix calls, the next prompt). ADR-0015 applies to them unchanged.
4. **An open `missing_evidence` finding (blocking or major) blocks completion**, except one from an L0 job that no later phase judged: that reviewer was denied the material on purpose. If a reveal or reconciliation, which has the evidence, does not retract it, it counts. An uncounted gap stays in the record, `result.md` (Kind column) and metrics (`by_kind`).
5. **The runtime checks the evidence itself before completion:** a validation exists, every planned check has a passed result for exactly the candidate's SHA, and every recorded log and output is still there with its recorded digest. Damaged evidence is not reused by a later validation or by a detached check; the check runs again.
6. **New park `evidence_incomplete`** when nothing is left to fix but 4 or 5 fails. The checkpoint question lists what is missing and offers recovery (`retry`, or `extra_review_round` when the rounds are used up) and hold; `dismiss_findings` only when a reviewer's opinion is the sole reason. Recovery validates the same candidate again and reviews it in one more round within the review budget, with no lead call. Until now a run whose validation was not passed stayed in `responding` without saying why.

## Why not
- Matching the text of a finding ("no evidence") would also drop real defects about evidence.
- Showing L0 the check results would end the blind review.
- Ignoring everything L0 says about evidence would hide false claims and weak verification.

## Consequences and limits
- A blind reviewer that labels a real defect `missing_evidence` is not acted on. The policy floor's independent L1 review always runs beside it, and the finding is shown in the reports.
- A blind reviewer that ignores the prompt and labels withheld evidence as a `defect` still causes a fix round. Real-model behaviour with the new prompts and schemas is **unverified**.
- An output over 8 MiB is compared by size only at completion (its digest was recorded when the check ran).
- Mode C checks the merged candidate's evidence, which is what completes the run, not each task's own `ready` logs.
- A run already parked under 0.6.1 keeps its old findings as defects; an extra round sends them to the lead once more.
- Document reviews (`doc_review`) keep `review-findings-v1`.
