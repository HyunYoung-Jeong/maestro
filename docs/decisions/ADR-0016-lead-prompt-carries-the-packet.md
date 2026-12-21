# ADR-0016: The lead's prompt carries its whole context packet

- Status: accepted (2026-12-19, step 3 of the fixes after the independent Gemini review of v0.4.2, finding F-02)

## Context
The runtime builds an L1/L2 packet for each lead (frozen interfaces, task decisions, contracts,
decision and handoff documents, retrieved memory), but `prompts.lead` used only `requirements.json`
and `request.md`, and no adapter told the lead where the packet was. Decisions, handoffs and memory
had no effect on the work.

## Decision
`prompts.lead` appends every other packet item inline, after the original request, each in its own
delimited block with its path, trust label and reason, under the packet's standing instruction that
all of it is data. Inline rather than a path to the packet dir, because:
- every adapter can read it: headless Claude refuses reads outside its working dirs, interactive Claude
  would need another `--add-dir`, and Codex runs with `-C <worktree>`;
- the packet is already bounded by `[packets] token_budget` (default 24000) and already filtered for
  secrets, so the prompt stays bounded and carries nothing a packet would not.

## Consequences
- Lead prompts grow by up to the packet budget. Headless adapters pass the prompt as before; the
  interactive adapter writes it to its prompt file.
- What the lead sees is exactly the frozen, hash-checked packet, so a run's lead context is
  reproducible from `.maestro/runs/<run>/lead/<task>/<packet>/`.
- Headless adapters pass the prompt as one argv element (ADR-0002). macOS limits the whole argv to about
  1 MB, so a 24000-token packet fits; Linux limits one argument to 128 KB, which a large packet in a
  multi-byte script could exceed. Lower `[packets] token_budget` there if a lead call fails to start.
- Each file block is bounded by a tag derived from the items and re-derived until no item contains it,
  so an item cannot end its block early or open a fake one. Packet items whose path or reason matches a
  secret pattern or canary are excluded like their content. A headless lead call whose prompt exceeds the
  argv limit (128 KiB on Linux, 768 KiB elsewhere) is refused before it is reserved (`prompt_too_large`).
- ADR-0021 chooses which optional documents fill the packet; the prompt names the ones left out.
