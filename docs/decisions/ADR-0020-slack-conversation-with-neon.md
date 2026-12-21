# ADR-0020: Slack as a conversation with Neon

- Status: accepted
- Date: 2026-12-21
- Scope: `neon_chat.py`, `slack_bridge` (`_handle`, `flush`, `serve`), `specialists` (Slack call cap and prompts). Amends ADR-0007 (HITL) and ADR-0011 (Slack transport). Builds on ADR-0009 (Neon = `chief_orchestrator`, `human_interface`).

## Context
The person wanted Slack to feel like talking with Neon, the Gemini conductor. Until now every Slack message was a runtime template built from DB fields, for example `Q-2 · checkpoint review_budget_exhausted @19 · 결정 요청`. Anything other than a thread reply, an exact option or a status keyword got "어느 질문에 대한 답인지 알 수 없습니다". The decision (2026-12-21): Neon writes the messages and answers free text, including free-text answers. Applying a decision stays with the runtime. If Neon is confident, its reading is applied without a confirmation round. A Neon call per message is acceptable.

## Decisions
1. **Opt-in.** `[slack] voice = "human_interface"` turns it on. Unset keeps the previous behaviour; every existing test runs that way. Any other value is `invalid_config`.
2. **Outbound voice.** Before a pending item of kind question, ack, resumed, report, held, stale, reask, clarify or confirm is posted, Neon (`human_interface`, method `slack_voice`) rewrites the runtime's text as a short Korean chat message. Its inputs are the notice, the run's summary and `result.md`, and the question with its options and recommendation. Buttons stay as they were. An item waits for its voice, and the items after it wait too, so the order holds. After `WAIT_S` (120 s), or if Neon fails or is rejected, the runtime's own text is posted (`slack_voice` keeps the reason).
3. **Inbound conversation.** Buttons, exact option replies and free-text answers to option-less questions are applied directly, as before. Any other DM text goes to Neon (method `slack_chat`): top-level messages, status words, and thread replies that match no option. Its inputs are the message, the open decisions with options, recommendation, reason and `option_version`, the three most recent runs' summaries and `result.md`, and the last 12 DM messages. Neon returns `{reply, intent: {run_id, question_id, choice | answer, confident} | null}`.
4. **The runtime applies; Neon proposes.** An intent is applied only when `confident` is true and it names a question that is open now. It goes through `questions.apply_answer` with the option version Neon saw: the same checks, dedup key (`slack:<event>`) and audit row as a button. The evidence keeps the verbatim text, the Slack user and channel, and `interpreted_by` (role, attempt id, intent). Neon's reply then serves as the "answer received" message (key `<question>:ack`). If the runtime refuses (stale, invalid), the runtime's refusal is sent instead of Neon's reply. When Neon is unsure, nothing is applied and its follow-up question is sent.
5. **No internal ids; facts come from the inputs.** Run, question, task, finding and call ids (`r-…`, `Q-1`, `T-1`, `F-01`, `lead-T-1-…`) mean nothing to the person, so Neon's text may not contain them. Neon gets names instead: each task's `deliverable`, each question's text, and option labels. A rejected text gets one more call whose prompt names what was wrong; if that is rejected too, the runtime's text is used. That text still carries ids, so this fallback is the exception.
   **Facts.** Every token with a digit in Neon's text must appear in its input files: numbers, ids such as `T-1` or `Q-2`, SHAs (a SHA may be shortened to 7+ characters), versions. Links, local paths, numbers in other scripts and texts over 3000 characters are rejected too. A rejected voice falls back to the runtime text; a rejected reply sends "지금은 답을 만들지 못했습니다…". This is deliberately looser than the report drafter's placeholders (ADR-0009): conversation needs free wording. The check still stops invented numbers, ids and SHAs.
6. **Calls.** Each Neon call is recorded under a run: the item's run, the question's run, the only open question's run, or else the newest active run. With no run, a fixed "nothing in progress" text is sent without a call. Slack calls do not count toward the run's `[review] max_real_calls`, because talking must never take away work calls. They have their own cap, `[slack] max_neon_calls_per_run` (default 60). They may run after the run has ended, so you can talk about a finished run. Default timeout is 120 s (`[specialists.timeout_seconds]`).
7. **Never in the ACK path.** Neon calls take 10–30 s. `serve` runs them on one worker thread with its own DB connection (`neon_chat.Worker`). The loop keeps draining, ACKing, piloting and flushing, and posts each voiced item on a later pass. An item a stopped `serve` left pending is picked up by the next one.

## Accepted limits
- Neon may phrase a fact loosely, for example calling a review round a review call. The check only guarantees that every number or id it writes exists in its inputs. It does not guarantee the number is attributed to the right thing.
- One worker thread: while Neon writes a long reply, other items wait (`WAIT_S` caps it).
- No commands (start or cancel a run) by chat. That was the larger option and was not chosen.
- Neon's per-run history is the last 12 DM messages, not a long-term memory of the conversation.

## Amendment (2026-12-21): after the independent Codex review
The Codex review (12 findings) led to these changes. Each has a regression test in `tests/test_neon_chat_review_fixes.py` that fails on ef17148.
- **A thread reply decides its own question only (F02).** A top-level message is about one run: the only run with open decisions, else the newest active run, with ties going to the newest created. Neon sees that run's records only: its summary, `result.md`, names, open decisions, and the DM history of that run (F08). Another run's data never goes into the call.
- **A decision with options is answered by choosing one (F03).** Neon's free-text `answer` counts only for a decision without options.
- **One transaction (F04).** `questions.apply_answer(..., within=)` commits Neon's reply and the turn's end with the decision, so a restart never reads the same message again.
- **A later answer or hold wins (F05).** `apply_answer(..., since=<turn received>)` is stale if the question was answered or held at or after the message arrived.
- **The option version of the replied-to message (F06)** goes with a thread reply. An answer against an older option set is stale, as for buttons.
- **A hold through Neon is confirmed (F07)** with Neon's reply, not refused.
- **Slack calls skip the work cap (F09)**, not just its count: only `[slack] max_neon_calls_per_run` limits them.
- **No read cursor across writes (F10).** `serve`'s report loop reads its run list first. With an open cursor, a commit from the Neon thread made the next write fail with "database is locked".
- **Stopping (F11).** `serve` lets the Neon item in hand finish and starts no other. `--once` reports pending Neon work as left.
- **Checks (F12).** The shortened-SHA exception applies only to hex prefixes (7+) of a 40+ character hex token. Ids glued to Korean text (`질문Q-1`) and hex ids without a digit (`r-abcdef…`) are caught.
- **F01 (confidence alone) is kept by decision.** If Neon is confident, its reading is applied, and the defences above bound that. The live test now checks that the applied option is the one the person meant.

## Amendment 2 (2026-12-21): after the Codex re-review
The re-review found 4 of those fixes incomplete and 10 new issues. Each fix below has a regression test in `tests/test_neon_chat_rereview_fixes.py`; all fail on 314dca8 except the serve-responsiveness test, which only strengthens a test.
- **The run is pinned when a message arrives (N03).** A reply under any message the bot sent for a run (report, Neon's reply ...) is about that run (N02). Otherwise the run is chosen when the message arrives: the only run with open decisions, else the newest active run. It is never recomputed, even after a restart.
- **A worker claims a turn before it calls Neon (N04).** Two `serve` processes never read the same message. A claim whose worker died is taken over after 10 minutes. *(Replaced by amendment 3: one `serve` per project.)*
- **Order is receipt order, not clock time (F05, N05).** A turn records the last decision row when its message arrived. A decision or hold recorded after that makes it stale. A Slack event received after the message but not processed yet holds the decision back. Neon's checked reading is kept, and the turn is decided after that event, with no second call.
- **Every Neon decision carries the option version the person saw (F03, F06, N01).** Options added while Neon reads make it stale.
- **Neon's reply is sent only if the runtime applied, held or could act on what it says (N06).** When Neon is sure but the runtime cannot apply it, the person gets a fixed "not applied" message instead.
- **A turn ends once (N07).** An error after the decision commits does not add a refusal.
- **Stopping (F11).** No retry starts after stop, and `--once` counts what the worker left after it stopped.
- **Checks (N08).** An id in Slack markup (`_Q-1_`, `*Q-1*`) is caught. A sign or leading point is part of a number (`-3` is not `3`).
- **Tests (N09, N10).** The live test requires the applied answer to come from the thread reply, with those words on record, and the top-level message to decide nothing. A serve test delivers a Slack event during a Neon call and requires its ACK before the Neon call ends.

## Amendment 3 (2026-12-21): two structural rules instead of case-by-case guards
The second re-review found more races of the same two kinds. Two rules now replace the per-case guards. Tests are in `tests/test_neon_chat_round3_fixes.py`; all fail on a876e67 except the serve-responsiveness test, which only strengthens a test.
- **One `serve` per project.** `serve` takes an OS lock on `.maestro/slack-serve.lock`. A second one stops with `slack_serve_running`, and the lock goes away when the process ends. So only one process and one Neon thread ever handle messages, outbox items and voice items. This replaces the turn claims and lease (N04, N14, N17).
- **A message is read against what was true when it arrived.** When a message is received, the runtime records three things with it (`slack_inbox.context`): the run it is about, the open decisions with their option versions, and the last decision row. It reads against these, not against the state when the message is handled (F05, N03, N11, N12).
  - A top-level message decides only decisions that were open then, against the option set shown then.
  - A thread reply decides its own decision only, against the version of the message it replies to.
- **A later instruction wins.**
  - A decision recorded after the message arrived makes it stale, unless it came from an earlier Slack message. So "보류해" then "아니 진행해" ends in "진행" (N15).
  - A message about the same run that is newer and not handled yet holds the decision back.
  - A Slack event that is not processed yet holds it back for at most 60 s, so an event stuck on an unresolved post cannot block it forever (N05, N16).
- **Smaller fixes.**
  - A direct free-text reply carries its message's option version (N13).
  - A reply under any post whose outcome is not yet known waits, like a reply under a question post (N02).
  - `--once` counts received but unprocessed messages (N18).
  - A stopping caller starts no fallback (F11).
  - Unicode dashes are read as minus, and `-.3` is its own number (N19).
- **Schema version 4 (N20).** A database from an earlier version is refused with the existing "recreate .maestro state" message. It is never half-used.
- **Tests (N09, N10).** The live test also requires the applied words to say "raise an error". The serve test delivers the event only once the Neon call has started, and requires its ACK before the call ends.

## Amendment 4 (2026-12-22): after the third re-review
Each fix has a test in `tests/test_neon_chat_round4_fixes.py` that fails on fd27082. The exception is the ACK-timing test, which only strengthens a test.
- **Neon's free-text decision is checked like its replies (N25).** For a decision without options, every number or SHA in Neon's answer must appear in the person's message or in the decision itself. Otherwise nothing is applied, and the person is told so.
- **Waiting for an unknown post (N22, N23).**
  - A reply under any known post goes to that post's run at once.
  - A reply under an unknown parent waits for unresolved posts for at most 10 minutes.
  - With voice on, a reply under a post that cannot be placed decides nothing. It gets a fixed "어느 메시지에 대한 답인지 찾지 못했어요" reply and never goes to another run.
- **The option set last shown (N24).** At receipt, a decision counts as open only if its question was posted to Slack. Its option version is the one in its last sent post, not a newer one still waiting for Neon's voice.
- **Turning voice off (N27).** `serve` without voice answers turns an earlier serve left pending with a fixed text. It also settles pending voice rows, so `--once` does not report them forever.
- **Replies stay in the thread the person wrote in (N28),** even if the question was posted again since.
- **Number check (N29).** `1,500` is one number. A 7–40 character hex word counts as a SHA even without a digit.
- **Stopping (F11).** The reservation transaction checks the stop flag again before a fallback starts.
- **Live test (N09, N30).** The applied words must say "error" without a negation. Every outbox item must be delivered, and each message the person wrote must have its reply delivered.

### Known limits, kept on purpose (outside this feature)
- **N21:** Button clicks and exact option replies are applied when processed, without the receipt-order check that conversational answers have. This is the existing Slack bridge path. A terminal hold made between the click's receipt and its processing (one `serve` pass, normally under a second) loses to the click. A follow-up may give buttons the same `superseded` check.
- **N26:** `reporting.drafter = "human_interface"` drafts reports synchronously in `serve`'s loop. This predates this ADR. With voice on, that draft is rewritten once more. Keep the drafter unset when voice is on. A follow-up may move drafting to the Neon worker.

## Amendment 5 (2026-12-22): a top-level message decides only when the decision is certain
The fourth re-review again found that guessing which decision a message outside a thread is about creates races (N33, N34, N35). Thread-only decisions were rejected as too inconvenient on a phone. The middle rule:
- **A reply in a decision's thread** decides that decision, against the option set of the post it replies to. This is unchanged.
- **Any other message** decides only when both hold at receipt. This covers a top-level message and a reply under a report, a list or a Neon reply.
  - Exactly one open decision (over all runs) had been posted to Slack.
  - Its last post's Slack ts is earlier than the message's ts, so the person saw those options.
- **With several shown decisions,** such a message decides nothing. The person gets "기다리는 결정이 여러 개라 … 해당 질문 메시지의 스레드에서 답해 주세요". Conversation still works.
- **Run guessing is no longer used for decisions.** `pick_run` now only chooses which run's records Neon talks about.

Two more fixes:
- **N31:** A run decision recorded in the terminal (`flow decide`) after the message arrived makes Neon's reading stale.
- **N32:** If an answer was held back for a later message about the same run, and that later message ended without a decision Neon read (failed, chat or not applicable), the earlier answer is not applied. The person is asked again.

Test changes:
- **N29:** Hex words are checked case-insensitively and inside labels (`SHA:deadbeef`).
- **N10:** The serve test times the ACK against the fake model's own sleep.
- **N09:** A keyword test cannot judge free wording. The live test now has the person type a fixed sentence and requires the applied words to be exactly that sentence. The reading is still Neon's, from words, not a button.

Tests are in `tests/test_neon_chat_round5_fixes.py`. They fail on 9b188c6, except the timing test, which only strengthens a test. N36–N40 (medium and low) are not addressed in this amendment.

## Amendment 6 (2026-12-22): Neon proposes, the person's click decides
Five reviews showed the same pattern. While a conversational reading was applied directly, new timing races kept appearing between a message's arrival, Neon's 10-30 s reading, and other decisions. Examples are a correction still queued, a post whose outcome was unknown, and a terminal grant made meanwhile. This amendment replaces D4's "applied when Neon is confident" (and amendments 3-5's ordering machinery):
- **Neon's confident reading decides nothing.** The runtime posts Neon's reply as a proposal (`kind proposal`). Below the reply it shows the decision's text and the option label in the runtime's own words, with one button: "'<option>'(으)로 확정".
- **The click goes through the ordinary button path.**
  - It is bound to the question and to the option set the person saw.
  - A proposal button confirms only the option it proposed.
  - A click after the decision was made elsewhere is stale.
  - The evidence keeps Neon's attempt and the words it read.
- **No direct conversational decision is left.** So the supersede check, the hold-back, the cached reading and receipt-order rules are gone, and `apply_answer` is back to main's form. The receipt-time `shown` rule from amendment 5 stays. It only chooses which decision a proposal may be about.
- **A decision without options cannot be proposed.** The person is told to write the answer in the question's thread, which records the words as they are.
- **A reply under a proposal** is about its decision.
- **N48:** Ids without a hyphen (`F01`, `Q1`) are internal ids too.
- **Known limit, kept:** N43 (and N21). A run decision made in the terminal (`flow decide`) leaves a checkpoint question open, so a later button click can grant the same extra round again. This is the existing button path and `flow decide`'s behaviour, not Neon's.

Tests are in `tests/test_neon_chat_round6_fixes.py` and fail on d12b88a. Tests of the removed ordering paths were deleted, and the tests that expected direct application now press the confirm button.

## Amendment 7 (2026-12-22): the confirm-button path
The sixth re-review found that the direct-decision pattern was closed, but raised new issues in the confirm-button path itself. Tests are in `tests/test_neon_chat_round7_fixes.py`, and each fails on 14b251f.
- **A click on a proposal whose post outcome is unknown waits (N51),** like a click on a question post, and is applied once the post is known.
- **What the person reads before clicking (N52, N53).**
  - The proposal starts with the runtime's own line: the option label, then what choosing it does ("보류", "진행: 리뷰 한 번 더", "답변으로 기록하고 진행"). So two options with the same label never look the same.
  - Then come the confirm hint and the first line of the decision, with internal ids removed. Neon's words come last.
  - Only the decision line and Neon's words are shortened to fit Slack's 3000 characters, never the option line.
  - The button text is fixed ("이 선택으로 확정").
- **The several-decisions notice replaces only a confident reading that cannot be placed (N54).** An ordinary answer goes out as Neon wrote it.
- **A proposal decided or changed before posting (N55)** goes out without a button. Its hint is replaced by "그사이 이 결정이 이미 정해졌거나 선택지가 바뀌어서, 확정 버튼은 붙이지 않았어요".
- **A reply in a thread holding a proposal (N56),** for example a report's thread, is about that proposal's decision.
- **A click on a decision already made another way (N57)** gets a "이미 다른 선택으로 정해져 있어" reply.
- **`--once` with voice finishes its pass (N58).** After the worker stops, what is still waiting for Neon is written and posted.
- **Checks (N48, N59).**
  - Every id named in Neon's inputs is refused whatever its shape. These are the values of `id` / `*_id` fields and the keys of the task and decision name maps.
  - Relative paths (`./`, `../`) and bare `www.` addresses are refused.
- **Turning voice off (N50).** A message whose turn was saved but which was not processed yet is answered only by the plain path, never twice.
- **Tests (N49, N60).** The several-decisions test uses a real Slack ts and the right run. The test for a message older than the post checks that nothing was offered.

## Amendment 8 (2026-12-22): one place per decision; fewer moving parts
The seventh re-review traced its three high findings (N61–N63) to two conveniences added in amendment 7: proposals bound to whatever thread the person wrote in (N56), and a final drain in `--once` (N58). Both are taken back rather than patched.
- **A proposal is always posted under its question's message.** When the person wrote elsewhere (top level, a report's thread), a fixed line there says where the button is ("확인 버튼은 해당 질문 메시지의 스레드에 올렸어요."). No thread is ever bound to a proposal, so a reply is placed only by the question post it is under (N56 revert; closes N61, N62). A click's stale notice therefore lands in that same thread (N68).
- **`--once` makes no final pass after the worker stops (N58 revert; closes N63, N65).** Known limit: with voice on, `--once` can leave reasks for Neon owed; run `serve` without `--once` to drain them.
- **Neon's words in a proposal (N66).** They stay only if they name the proposed option's label and no other option's label. Otherwise the proposal carries the runtime's lines alone. A proposal that expired before posting keeps only the runtime's lines (N55).
- **The decision line in a proposal (N67)** loses dashed ids (r-…, F-01) and ids its inputs name, never words like S3 or R2.
- **A voice-off restart (N64)** deletes, rather than fails, the turns of messages it has not processed, so whichever serve handles the message next (plain or Neon) answers it.
- **Known limits kept (N48, N53, N59).** Ids written only inside free text, a single option label over Slack's limit, and plain relative paths such as `src/a.py` are not caught.

## Amendment 9 (2026-12-22): every decision by a click, free answers too
The eighth re-review found one high finding (N71). With voice on, a reply in an option-less decision's thread was still recorded at once as its answer, so a short "네" to Neon's own follow-up could settle the decision.
- **With voice on, a thread reply to an option-less decision goes to Neon like any other message (N71).** When Neon is sure the person is answering, the runtime proposes the person's own words, never Neon's, as the answer, with one confirm button. Only the click records it, with the same evidence as an option click. Answers over 500 characters are not proposed; they are typed in the terminal. With voice off, the reply is recorded directly, as before.
- **The note left where the person wrote** says only that the answer was posted in the question's thread. It never promises a button that may not be attached (N72).
- **A click that loses to another decision always hears back (N74),** also when it is replayed after a restart. The notice's key is the click's, so it is posted once.
- **What an option does (N75).** The retry template reads "진행: 실패한 검사 다시 실행", so it never looks like a plain option with the same label.
- **Checks (N77, N67).**
  - An id wrapped in Slack italics (`_A_`) is still an id.
  - The decision line drops only run/lead/job hex ids, `X-n` ids and the multi-character ids its inputs name. It keeps UTF-8, SHA-256 and single letters.
- **Records (N78).** An expired proposal stores the text that was shown, so Neon's history never reads a button prompt that was not posted.
- **Stopping (N79).** The Neon worker sees serve's stop signal at once, not only after the loop ends.
- **Known limits kept.** N66 (Neon words that name the proposed option yet describe it wrongly), N73 (a proposal that follows a reposted question to its newest message) and N76 (an unknown question post is not counted as shown) are recorded for a later branch.

## Known limits at the end of this branch (2026-12-22)
The person decided to stop here: voice is opt-in and rarely used. The ninth re-review's open items are recorded, not fixed, for a later branch.
- **N81: an exact option reply still decides at once with voice on.** A reply in a question's thread that is exactly an option id, or a template's label or alias (e.g. "다시 해", "보류"), is applied directly, as without voice. So a short reply to Neon's own yes/no follow-up decides when it happens to be such a word. "네", "응" and "그래" are not aliases. Fix later: with voice on, decide only by clicks (an exact reply becomes a proposal).
- **N82: voice is read at handling time, not receipt.** A message received with voice on but handled after a voice-off restart follows the voice-off rules, so a free reply can be recorded directly. Fix later: handle a message with the voice setting stored at receipt.
- **Medium.**
  - N72: the note elsewhere is also sent when the proposal post was definitely rejected.
  - N83: no stale notice for a losing free answer.
  - N84: "실패한 검사 다시 실행" is also shown for a lead retry.
  - N85: expiry cuts a multi-line free answer.
  - N86: reconciliation can overwrite a delivered proposal's stored text.
  - N87: the chat prompt's confidence rule names options only, so a real Neon may not propose free answers.
  - N88: an answer over 500 characters gets FREE_TEXT instead of the terminal route.
  - N89: Slack emphasis between a sign and a number hides the sign from the facts check.
- **Low.** N90: the stale free-answer test does not flush the proposal.
- **Earlier limits still stand:** N21, N26, N43, N48, N53, N58, N59, N66, N73, N76.

