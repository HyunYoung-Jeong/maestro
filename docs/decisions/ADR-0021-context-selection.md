# ADR-0021: One copy per document, and optional context chosen by relevance

- Status: accepted (2026-12-22, requested by the human)
- Scope: L2/L3 packets. Amends ADR-0018 D1 ("untagged documents pass") and ADR-0016 (what the lead prompt lists). Levels L0–L3, topic/run filtering, secret exclusion, grants, destinations and the packet budget (24000 tokens) are unchanged.

## Problem
The context bundle holds every decision and handoff at `base_sha`. `build_packet` added them in path order, then memory items, and cut whatever came last at the budget. So:
- a decision found by memory retrieval was delivered twice (`context/<path>` and `memory/<path>`);
- 20 unrelated decisions without metadata filled the budget and the retrieved knowledge document was cut (synthetic test: 2.4k → 98k characters of lead prompt);
- those decisions also took most of the provider's 8 result slots.

## Decision
1. **One item per document.** Contracts, bundle entries and memory items carry their repository path. The same path with the same sha256 is one item. The first origin (contract, then bundle, then memory) gives the item its path, provenance and trust; the item is mandatory, and has the lowest level, of any origin; `origins` keeps every origin as it came (path, ref, provenance, trust, reason, mandatory, level). The prompts show every differing trust. Other bytes at the same path stay a separate item, ranked as their own origin.
2. **Mandatory first.** Request, requirements, answers, run-time decisions, contracts and `decision_refs` are placed before anything optional and are never cut; if they alone exceed the budget the packet blocks, as before.
3. **Optional documents are ranked** (`packets._select`), in this order:
   1. documents named by path, a tail of the path, or id in the request, the user's answers (not the agents' questions), or the frozen brief, plan and contracts. The JSON items are read as their string values. A tail inside another path names nothing;
   2. relevant bundle documents and memory results in turn, each list best first, so neither starves the other. A bundle document is relevant if its metadata names the topic, the run or `global` (`topic: global`, or `scope: global` as `flow decide` writes it); if its title or file name shares a word with the goal, deliverable, criteria, owned paths or topic; or if its body shares at least three of those words and a third of them, not counting words most documents use. Memory keeps its provider's order;
   3. the newest handoff nothing ties to the task: the project's last known state.
   Optional items that are not documents (author claims) come after all of them: candidate text never displaces a chosen document.
4. **Recency.** The bundle records each document's last first-parent commit time (`committed_at`); a document merged in counts from the merge. Handoffs are state reports: at most the three newest relevant ones are included (`topic: global` ones are not counted). For decisions, time only breaks ties, because an old decision still holds.
5. **What stays out is visible.** Such documents are listed in `excluded` as `low_relevance`, `older_handoff` or `token_budget`. The lead prompt names up to 40 of them; the lead can read them in its worktree. A reviewer has only its packet, so it does not see that list.
6. **Retrieval slots.** A ranked query without required refs is asked with a grant that leaves out the kinds the bundle already carries (`decision`, `handoff`), so they take none of the provider's results or tokens. Required refs keep their contract: any permitted kind, blocked beyond the caps. (A first version over-fetched and trimmed afterwards; the independent review showed that let required refs pass the caps and could drop knowledge that fit, so it was replaced.)

## Consequences
- `topic: global` (or `scope: global`) makes a decision always eligible, but it is still optional: a full budget can cut it, and packets below L2 carry no decisions. A rule that must reach a task goes in `decision_refs` (L2 and up), a contract ref (L1 and up), or the brief's constraints and criteria (every level). An untagged decision with no word in common with the task is now only named.
- A decision-kind source outside `docs/decisions/` (a memory proposal with another locator) is no longer found by ranked retrieval; it is still reachable as a required ref.
- Relevance is word matching with crude stems. A Korean request does not match an English document unless they share identifiers, a topic or a reference. Upgrade path: a memory provider with semantic scores.
- A document tagged with another topic stays out even if the request names it; `decision_refs` is the way to include it.
- `POLICY_VERSION` is 2, so packet ids change once. Older `context-vN.json` files without `committed_at` still work (ties break by name).
