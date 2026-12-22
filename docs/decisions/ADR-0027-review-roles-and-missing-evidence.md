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
5. **The runtime checks the evidence itself before completion** (see the amendment for what it checks). Damaged evidence is not reused by a later validation or by a detached check; the check runs again.
6. **New park `evidence_incomplete`** when nothing is left to fix but 4 or 5 fails. The checkpoint question lists what is missing and offers recovery (`retry`, or `extra_review_round` when the rounds are used up) and hold; `dismiss_findings` only when a reviewer's opinion is the sole reason. Recovery validates the same candidate again and reviews it in one more round within the review budget, with no lead call. Until now a run whose validation was not passed stayed in `responding` without saying why.

## Why not
- Matching the text of a finding ("no evidence") would also drop real defects about evidence.
- Showing L0 the check results would end the blind review.
- Ignoring everything L0 says about evidence would hide false claims and weak verification.

## Consequences and limits
- A blind reviewer that labels a real defect `missing_evidence` is not acted on. The policy floor's independent L1 review always runs beside it, and the finding is shown in the reports.
- A blind reviewer that ignores the prompt and labels withheld evidence as a `defect` still causes a fix round. One real run (2026-12-23) had both CLIs accept both schemas, and neither blind reviewer reported withheld evidence; no reviewer had a finding, so how real models choose `kind` and judge a finding in a reveal is still **unverified**.
- Mode C checks the merged candidate's evidence, which is what completes the run, not each task's own `ready` logs.
- A run already parked under 0.6.1 keeps its old findings as defects; an extra round sends them to the lead once more.
- Document reviews (`doc_review`) keep `review-findings-v1`.

## Amendment (2026-12-23, after an independent code review)
1. **A recovery decision is not a requirement.** An option picked on a checkpoint the runtime asked (such as `retry`) no longer reaches `run-decisions.json`: the question quotes findings, and that item goes to blind reviewers too. A person's free text on such a checkpoint is kept, without the question.
2. **What intact evidence is.** The stored validation can be read and still has the digest its append-only `validation_recorded` event names (validations of 0.6.1 and older have none; the rest applies to them too). Every planned check, and every one of its configured replicates, passed with exit code 0 for the candidate's SHA; every log and output has its recorded name, digest and size and still holds those bytes; the metrics and the reproduction table are the ones worked out again from the `metrics.json` files. A missing field, damaged JSON, a link or an unreadable file is such a problem, never a crash. Runtimes from 0.5.0 (the first with this state schema) record all these fields, so nothing is excused for age.
3. **A recovery is for one candidate.** The park and the approved recovery name `candidate_id` and `candidate_sha`. If a worktree (mode C: any task's or the integration's) holds another commit or uncommitted changes, before or after the approval, while a candidate is frozen or while the checks run, the run parks again and says which commit to restore. The comparison is always with the approved candidate, never the latest recorded one, and it is made again in the transaction that starts the round or records a failure. `flow ready` refuses another candidate before it is recorded or checked. This holds until the review round starts, the plan changes, a check runs and fails, or the runtime commits a lead's work; a check that could not run and a blocked packet do not end it.
4. **From L1 on a packet has `candidate/commit.json`,** the SHA the runtime froze, apart from `evidence/`, so a reviewer can compare the two; the prompt names the file only if the packet has it (one frozen by an older runtime does not). A blind packet is unchanged.
5. **Files of any size are hashed, in a stream, before the deciding transaction** (`reviews.evaluating`). Inside it only metadata (size, mtime, ctime, inode) is compared; a file that changed since counts as changed. The write lock is never held while a file is read, except a `metrics.json` (at most 64 KiB).

6. **A detached check's stored record is reused only for the same check and replicate,** besides being intact.

Limits: a changed worktree must be restored (or the run cancelled or replanned); there is no option to recover with the new commit. The digests are kept per process, so every `flow respond` or `flow decide` reads the outputs once.

## Amendment 2 (2026-12-23, after a third code review)
1. **A recovery calls no lead.** While an approved recovery holds, no task owes a lead call, also when a person made and committed the candidate (no `lead_committed` event). Once its round started, or a check ran and failed, the usual rules apply.
2. **Every task is compared again in the transaction that records a mode C `ready` result.** If any worktree moved during the check, the run parks and the result is not recorded; otherwise a failure there would have ended the recovery and let the other task's commit in. A result that comes after the run was parked or replanned (an overlapping `flow ready`) is not recorded either.
3. **A finding a person dismissed stays dismissed** in every later evaluation of the run, not only in the one that follows the answer.
4. **One validation per review round.** `validation_passed` names the `validation_id` whose results the reviewers got (a new or a reused one). The later phases of the round, the completion, specialist inputs and `result.md` use that row, never a newer one made under other check settings; `completion_verified` names it too. In mode C its settings are compared with the current ones as well. A round an older runtime started names none: the newest passed validation counts if the candidate passed under one setting only, else there is none (`no_validation`), and the run parks for a recovery.
5. **Replicates have files of their own, and output lists are complete.** Two replicates whose `log` or `outputs_dir` is the same file or directory are one run (`replicates_not_independent`). A regular file in the output directory that the record does not list, or one listed twice, is `outputs_incomplete` (macOS's `.DS_Store` is ignored). A detached check's stored record counts only for the files in its own directory. All of it applies to records of older runtimes: they have these fields.
6. **Damaged results are shown to nobody** (`reviews.evidence_shown`). A reveal or reconciliation packet, a specialist's `evidence.json` and `result.md` say that the record is damaged and why (reason codes only), without any value from it. A specialist sees `passed: null` with a `damaged` list; the format of an intact record is unchanged. A failed validation is no evidence, so only its stored record is checked. Document gates use the same check, so the files behind them are hashed before the completing transaction and before a report's (`specialists.hash_gates`), like the candidate's own.

No schema change: the new facts are fields of append-only events, and older events without them are read as said above.
