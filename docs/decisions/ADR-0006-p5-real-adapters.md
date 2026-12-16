# ADR-0006 — P5 real-adapter settings and the five combination probes

- Date: 2026-12-16 · Status: accepted for P5 · Evidence: `scripts/step0/probe_p5.py`, raw results in the git-ignored `.maestro/step0/p5/` (7 real calls, canary fixture only).

## Probe results (all **real**)
| ADR-0005 A4 item | Result | Consequence |
|---|---|---|
| Claude lead with `--safe-mode --strict-mcp-config --permission-mode acceptEdits` | ✅ edits and new files work; the project CLAUDE.md canary was not seen | use it for the Claude lead |
| Claude lead running tests with Bash | ❌ under `acceptEdits`, Bash calls are permission-denied in `-p` mode (`permission_denials`) | the lead tool set stays `Read,Edit,Write,Glob,Grep`; the runtime runs the registered checks on the frozen candidate (ADR-0005 R1′). No unverified allow-list flag is used |
| Codex `exec resume` sandbox | ❌ a thread started with `-s workspace-write` (or `read-only`) runs read-only after `exec resume`, and writes are rejected as approval requests. The CLI suggests `--config approval_policy=...`; that is unverified and not used | the Codex lead does **not** resume: each round is a fresh `exec -s workspace-write` with the packet and the previous findings (headless controller, spec §4.4). Codex resume stays usable only for read-only follow-ups |
| agy `--mode plan --sandbox --settings <deny>` + `--json-schema` | ✅ `structured_output` returned | usable for P8 read-only roles |
| Codex prompt starting with `-`, passed with one leading space | ✅ correct structured result | keep `base.safe_positional` |

Also observed: Codex `exec` loads the project's AGENTS.md (the fixture canary appeared). That is expected for a lead working in its worktree; reviewers keep running in a materialized packet dir. `-o <file>` worked in the real P3/P4 review runs, so it is now **verified** for `codex exec`.

## effort_map (ADR-0001 C8) — values used for real runs
Only values already exercised in P1/P5:
- Claude: model alias `sonnet`, effort via `--effort low` → `effort_map: {low: {flags: ["--effort", "low"]}}`.
- Codex: `gpt-6.3-astra`, effort via `-c model_reasoning_effort=low` → `effort_map: {low: {flags: ["-c", "model_reasoning_effort=low"]}}`.
- agy: the effort is the model-ID suffix → `effort_map: {low: {model_id: "gemini-4-hydrogen-low"}}` (P8).
Other efforts stay unconfigured until measured. These live in config (`models.yaml`), never in code.
