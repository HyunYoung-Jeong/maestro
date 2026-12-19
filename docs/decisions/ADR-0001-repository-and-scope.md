# ADR-0001 — Repository layout, naming, scope cuts and initial decisions

- Date: 2026-12-16 · Status: **accepted** (human-approved plan) · Supersedes: none

## Context
The two private specs (orchestration v1.7, memory v1.0) define a single repo with a `main` template branch and a `runtime` package branch. They also require compatibility with v1.4–v1.6 artifacts and name things `orchestra_*`. The analysis and the conflicts it found are in `docs/IMPLEMENTATION_PLAN.md` (§2, C1–C12).

## Decisions
| ID | Decision | Rationale |
|---|---|---|
| D1 | **Two repos**: `maestro` (runtime + memory packages + dev docs) and `maestro-template` (GitHub template). This is a deliberate departure from the spec's two-branch layout | Normal default-branch CI, PR and Dependabot behaviour. Maestro's own dev history never leaks into derived projects. The pin mechanics are unchanged: the template pins a full `maestro` SHA |
| D2 | Codex lead/reviewer default model `gpt-6.3-astra` (spec text said "Astra 6.2") | Current installed default. Configurable in `models.yaml` |
| D3 | Both repos **public** (creation and push still need explicit approval) | Derived projects can install the runtime without tokens |
| D4 | Real-CLI verification budget: small, about 30–50 calls in total across the three CLIs, effort `low` where possible, Claude `--max-budget-usd` per call, harmless canary fixtures only | Step 0/1 need real calls, and cost and data transfer must stay bounded |
| C1 | Naming: distribution `maestro-runtime`, import `maestro`, state dir `.maestro/`, env `MAESTRO_RUNTIME_DEV`. The `./dev/flow` command and its subcommand names stay as in the spec | User-chosen project name. The CLI contract is preserved |
| C3 | **No legacy readers** for v1.4–v1.6 artifacts. Schemas keep the spec numbers (brief v2, plan v3), every artifact carries `schema_version`, and older versions are rejected through one migration hook. Same-version restart/resume idempotency stays in scope | No earlier runtime ever existed |
| C4 | Phase order: the A/B review loop (P4) comes before Slack/iTerm2 (P5) | Slack resume depends on `needs_decision`, review jobs and checkpoints |
| C6 | Decision IDs use `D-YYYYMMDD-<uuid4 hex>`. Memory exact lookup accepts any stable ID | Orchestration spec is the source for this |
| C8 | Model registry `effort_map` values may be `{model_id, flags}`, because agy encodes effort in model IDs. Carbon `extra` is `unsupported` until measured | Carbon has only low/medium/high |
| C10 | Runtime loads the memory provider by name from config. Bootstrap installs all packages from one SHA | Runtime depends only on `memory-interface` |
| C11 | Until the first `maestro` tag, use only the `--dev` (editable) install. Template acceptance (MEM-19) runs after tagging | Pin values don't exist yet |
| — | First delivery = P0–P4. P5–P9 get re-planned from P1 measurements and re-approved | Scope control |

## Consequences
A change that touches both the template and the runtime takes two steps: a `maestro` commit, then a `maestro-template` pin bump. Spec text that says "runtime branch" means the `maestro` repo. Acceptance tests about legacy recovery become "rejects old schema" tests.

## Counter-review
A separate-context agent reviewed these decisions. It agreed with C3 (narrowed as above), C4 and the headless-first default. It proposed the two-repo option the human chose for D1. It added three risks that the plan now covers: supervisor process ownership with SQLite WAL, a staged state machine, and dependency choices (`fastjsonschema` over `jsonschema`).

## Amendment (2026-12-16): D4 budget latitude
The human relaxed D4: when more real calls would raise quality (independent reviews, real re-runs after fixes, extra probes), the agent may use them without asking per call. The other D4 limits are unchanged: canary fixtures only, effort `low` by default, Claude `--max-budget-usd` per call, no secrets or private specs sent. Every real call is still recorded in `docs/TEST_RESULTS.md`. Creating outside resources (a Slack app, new repositories) and permission changes still need explicit approval.

## Amendment (2026-12-20): C10 as built
C10 said the runtime depends only on `memory-interface`. As built (since P4) it also requires `maestro-semantic-memory`: the File provider is the approved fallback when the configured provider cannot load, so the runtime imports it directly, and the memory bridge uses that package's git-source helpers (`catalog_from_docs`, `read_verified`) to seed and verify records. The provider is still chosen by name in `memory-policy.yaml`, and the Tree provider is imported lazily. A third-party provider therefore installs alongside `semantic-memory`, not instead of it. Loading providers through entry points and moving the helpers into `memory-interface` is deferred until a second provider package exists. Found by the independent review of v0.4.2 (F-15).
