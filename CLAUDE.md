@AGENTS.md

Claude Code specifics:
- Delegate independent work to subagents in parallel. Give each a clear goal, file ownership, and a done-condition. Verify their output yourself with diffs and tests.
- After a phase is implemented, request an independent Codex review (codex plugin). This sends data to OpenAI, so stay within the approved budget.
