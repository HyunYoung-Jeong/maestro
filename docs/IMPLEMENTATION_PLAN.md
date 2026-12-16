# Maestro — 사전 분석 보고서 및 통합 구현 계획 (v1, 사용자 결정 D1~D4 반영)

> **승인됨 2026-12-16.** 실행 범위: **P0 → P1(소규모 실측) → P2 → P3 → P4**. P4 종료 후 P1 실측 결과로 P5~P9를 재계획해 다시 승인받음. 원격 repo 생성·push는 별도 승인.

## Context

`docs/`의 두 설계서(Orchestration v1.7, 891줄 / Memory v1.0, 489줄)를 기반으로 범용 Multi-LLM Orchestration Framework **Maestro**를 새로 만든다. 현재 디렉터리는 **Git 저장소가 아니며**, 내용물은 빈 `.gitignore`, `.DS_Store`, 두 설계서뿐이다. GitHub에 `maestro` repo는 아직 없다. 이 문서는 (1) 분석 결과, (2) 환경·CLI 실측, (3) 설계서 충돌·위험, (4) 통합 구현 계획, (5) 초기 구조, (6) 사용자 결정 사항을 담는다. 승인 후 Phase 0(repo 초기화)과 Step 0부터 진행한다.

---

## 1. 환경 실측 (2026-12-16, 읽기 전용 명령만 실행)

| 항목 | 결과 |
|---|---|
| OS / 터미널 | macOS 26.6.2, iTerm2 3.7.10 (Python API 서버 활성), tmux 3.8a (설정 파일 없음) |
| Python | 3.14.8 (기본), 3.12.13, uv 0.12.1 · SQLite 3.53.4, **FTS5 + trigram tokenizer 동작 확인** |
| Git / GitHub | git 2.55.0, gh 2.97.0 로그인됨(scope: repo/workflow), 기본 브랜치 `main` |
| Claude Code | 2.1.348 · `-p`, `--output-format json/stream-json`, `--json-schema`, `--model`, `--effort`, `--session-id`, `--resume`, `--fork-session`, `--no-session-persistence`, `--bare`, `--setting-sources`, `--strict-mcp-config`, `--tools`, `--permission-mode`, `--agents`, `--bg`, `--max-budget-usd`, `--tmux`, `-w` 확인 |
| Codex | codex-cli 0.177.4 · `exec --json`, `--output-schema`, `-o`, `-m`, `-s read-only/workspace-write`, `--ignore-user-config`, `--ignore-rules`, `--ephemeral`, `exec resume`, `review`, `--worktree` 확인. 현재 기본 모델 **`gpt-6.3-astra`**(effort xhigh). 모델 카탈로그: astra 6.3/6.2/6, sol, terra, luna 등, effort `low…max, ultra, persistent`. `multi_agent`(deprecated, on) / `multi_agent_v2`(stable, off) |
| Antigravity | agy 1.5.31 · `-p`, `--output-format json/stream-json`, `--json-schema`, `--model`, `--effort none…max`, `--conversation`, `--sandbox`, `--mode plan`, `--settings`, `acp`. 모델 ID에 effort가 붙어 있음: `gemini-4-neon-{low,medium,high,xhigh}`, `gemini-4-carbon-{low,medium,high}`, `gemini-4-hydrogen-{low…xhigh}` |
| Claude Code 플러그인 | `codex@openai-codex` 설치됨 → Step 1 수동 기준선(`/codex:review`) 바로 가능 |
| Slack | 토큰·앱 설정 없음 → 실제 왕복은 사용자 워크스페이스/앱 생성 필요 |

### 1.1 Codex 공식 문서 대조 (docs: learn.chatgpt.com/docs/*)

- `exec --json`: `thread.started`(thread_id), `turn.completed.usage`(input/cached/output/reasoning tokens). **실제 model/effort는 JSON 스트림에 없음** → rollout 파일(`~/.codex/sessions/.../rollout-*.jsonl`의 `turn_context.model/effort`)에서만 관측(`--ephemeral` 시 없음) → 관측값 `unreported` 처리 필요.
- effort 비대화형 지정: `-p NAME`(=`$CODEX_HOME/NAME.config.toml`) 또는 deprecated `-c model_reasoning_effort`. `--ignore-user-config`와 `-p` 병용 가능 여부 미검증.
- 재개: `codex exec resume <thread_id>` (단 resume에 `-s` 없음 → 원래 sandbox 승계 여부 Step 0 확인).
- 격리: `--ignore-user-config`, `--ignore-rules`, `--ephemeral`, `-s read-only`(Seatbelt). **전역 `~/.codex/AGENTS.md`는 항상 로드**(비활성화 방법 문서에 없음) → 리뷰어는 인증만 복사한 별도 `CODEX_HOME` 필요(실측 대상). web_search 기본 `cached` → `web_search="disabled"` 필요. MCP는 sandbox 밖에서 실행.
- 커스텀 agent: `.codex/agents/*.toml` 실재(`name`, `description`, `developer_instructions`, 선택 `model`, `model_reasoning_effort`). subagent는 부모 sandbox 승계. `--json`에서 subagent 스레드 관찰 가능 여부 미검증.
- `codex exec review`: `--output-schema` 미지원 → Maestro 리뷰는 `exec` + 자체 스키마로.
- codex-plugin-cc: `/codex:review`, `/codex:adversarial-review`, `/codex:rescue` 등, app-server JSON-RPC 사용.

### 1.2 Antigravity(agy) 공식 문서 대조 (antigravity.google/docs/*)

- `-p --output-format json`: `conversation_id`, `status`, `response`, `usage`(토큰), `structured_output`(`--json-schema` 시). **실제 model·비용 필드 없음** → 요청값만 기록, 관측값 `unreported`. 기본 타임아웃 없음 → `--print-timeout` 필수.
- 재개: `--conversation <id>`. 다중 턴은 `--input-format stream-json`. ACP(`agy acp`)도 문서화돼 있으나 최근 버그 수정 중 → MVP는 print 모드.
- effort: 모델 ID 접미사와 `--effort` 둘 다 존재, 충돌 시 우선순위 미문서화. **Carbon은 low/medium/high뿐 → `extra` 불가.**
- 격리: **사용자 전역 규칙(`~/.gemini/AGENTS.md`, GEMINI.md, rules)을 끄는 스위치 없음**, MCP/plugin도 세션 단위 비활성화 불가. 도구 전체 차단 스위치 없음 → `--settings`의 `permissions.deny` 조합 + `--mode plan`. **거부된 도구 호출도 exit 0** → stderr 검사 필요. `--sandbox`는 셸 명령만 제한(Seatbelt).
- 대화형 Neon이 `./dev/flow submit` 실행: `permissions.allow: ["command(./dev/flow submit)"]`로 가능.
- 결론: Carbon/Hydrogen의 "입력 격리"는 별도 HOME 실측 전까지 `unverified`.

### 1.3 Claude Code 공식 문서 대조 (code.claude.com/docs)

- `-p --output-format json --json-schema` → `structured_output`, `session_id`, `total_cost_usd`(클라이언트 추정). 실제 model은 stream-json `system/init`에만. **실제 effort 보고 없음.**
- `--session-id <uuid>`로 사전 발급 후 `--resume <id>` 헤드리스 재개 가능.
- **구독 OAuth 유지 격리**: `--bare`는 API key 강제라 부적합. 대신 `--safe-mode`(CLAUDE.md·skills·plugins·hooks·MCP·agents 비활성, 인증 유지) + `--strict-mcp-config` + `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` + 중립 cwd. 조합 자체는 미검증 → Step 0 canary 실측.
- 읽기 전용: `--tools "Read,Grep,Glob"` + `--disallowedTools` + `--permission-mode dontAsk`. **`plan` 모드는 읽기 전용 아님.** sandbox는 Bash만 감싸며 문서상 "보안 경계 아님" → 강한 경계는 컨테이너/VM 권장. 결론: 리뷰어 읽기 전용은 "도구 제거" 방식으로 enforced, 네트워크 차단은 셸 도구 미제공으로 간접 보장.
- Subagent: `.claude/agents/*.md`(model, tools, permissionMode, effort 등), `CLAUDE_CODE_SUBAGENT_MODEL(+_FORCE)`. stream-json `--forward-subagent-text` 이벤트의 `parent_tool_use_id`로 위임 추적 가능.
- **Agent Teams: 실험적, `-p`에서 동작 안 함**, split pane은 대화형만 → `--mode team`은 interactive Claude 리드 전용으로 후순위.
- Bash 도구 기본 2분/최대 10분(`BASH_*_TIMEOUT_MS`) → `review.wait_seconds` 기본 60초는 안전. `claude --bg` + `claude agents --json`으로 장기 job 관찰 가능(research preview).
- `--max-budget-usd`: `-p` 전용, 초과 가능한 추정치 → 예산의 보조 수단.

### 1.4 종합: 공급자 공통 제약

1. 세 CLI 모두 **실제 effort를 보고하지 않음**, Codex·agy는 실제 model도 출력하지 않음 → `observed_*: unreported`가 기본값(설계서 §2.3과 일치).
2. 전역 사용자 지침 차단: Claude는 `--safe-mode`로 가능성 높음, Codex는 별도 `CODEX_HOME`, agy는 별도 `HOME` 필요(인증 깨짐 위험). → blind/independent 격리 "enforced" 판정은 Step 0 canary 통과한 CLI만.
3. 읽기 전용 리뷰어: Codex `-s read-only`(OS sandbox) > Claude 도구 제거 > agy deny 규칙(+거부 시 exit 0 주의).

---

## 2. 설계서 충돌·불명확 사항과 제안 해결책

| # | 문제 | 제안 |
|---|---|---|
| C1 | **명명**: 설계서는 `multi-llm-dev-template`, `orchestra_runtime`, `.orchestra/`, `ORCHESTRA_RUNTIME_DEV` 사용. 사용자는 Maestro/maestro 지정 | 배포명 `maestro-runtime`, import `maestro`, 로컬 상태 `.maestro/`, env `MAESTRO_RUNTIME_DEV`. CLI 진입점 `./dev/flow`와 하위 명령 이름은 설계서 그대로 유지(계약 보존). Memory 패키지 import명 `memory_interface`, `semantic_memory` 유지 |
| C2 | **개발 문서 위치**: 사용자가 요구한 Maestro 자체의 Architecture/Plan/Decision/Handoff 문서와, 템플릿(`main`)이 파생 프로젝트에 복사하는 `docs/memory/`·`docs/decisions/` 골격이 같은 경로를 씀. main에 두면 Maestro 개발 이력이 모든 파생 프로젝트로 복사됨(§1 "새 프로젝트에는 이전 기록이 없다" 위반) | (D1로 해결) Maestro 개발 문서는 `maestro` repo의 `docs/`에만 둔다. `maestro-template`의 `docs/memory|decisions|handoffs/`는 빈 골격 + 예제만 |
| C3 | **레거시 호환**: v1.4 계획 없는 run, v1.5 plan v1, v1.6 plan v2, `source: user` 등 이전 실행 기록의 호환 읽기를 여러 절에서 요구. 그러나 이전 런타임은 존재한 적이 없음 | **호환 리더를 구현하지 않음.** 스키마는 설계서 번호(brief v2, plan v3)를 그대로 쓰고, 모든 산출물에 `schema_version` + 거부만 하는 migration hook 하나를 둠. "이전 기록 복구"·"v1.5 plan v1" 인수 테스트는 "구버전 스키마 거부" 테스트로 대체. **같은 버전 run의 재시작·중복 호출 0 재개는 그대로 핵심 범위** |
| C4 | **Step 순서**: 사용자 순서는 Slack(5) → Dual-Lead/Review(6). 설계서 Step 2의 통과 기준은 "A·B 모두 리뷰까지 끝난다", Slack은 Step 3 | A·B + 상대편 independent 리뷰 루프를 Phase 4(Orchestration)에 포함. Phase 6은 C 병렬·위험 기반 리뷰·two-pass blind로 정의. 사용자 의도(Slack 전 리뷰 미완)와 다르면 조정 |
| C5 | 설계서 Step 1 **수동 기준선**(Claude→Codex, Codex→Claude 수동 교차 리뷰)이 사용자 순서에 없음 | Phase 1에 포함(유료 호출 필요) |
| C6 | **결정 ID 형식**: Memory 예시 `D-012` vs Orchestration `D-YYYYMMDD-<uuid hex>` | Orchestration 형식이 원본. Memory exact lookup은 임의의 stable ID를 받음 |
| C7 | **Codex 리드 모델**: 설계서 "Astra 6.2", 설치 기본값 `gpt-6.3-astra` | D2: `gpt-6.3-astra` |
| C8 | **effort "extra"**: Carbon은 agy 목록에 `xhigh` 변형이 없음. agy는 모델 ID 접미사와 `--effort` 플래그 두 경로가 존재 | registry `effort_map` 값을 `{model_id, flags}` 형태로 확장. Carbon `extra`는 Step 0 실측 전까지 `unsupported` |
| C9 | Memory §2 트리의 `runtime/` 디렉터리 vs Orchestration의 `runtime` **브랜치** 루트 | (D1로 해결) `runtime/` = `maestro` repo 루트 |
| C10 | runtime은 interface에만 의존하지만 기본 FileMemoryProvider는 semantic-memory 패키지에 있음 | bootstrap이 세 패키지를 동일 SHA에서 설치. runtime은 config의 entry-point 이름으로 provider 로딩(직접 import 없음) |
| C11 | **pin 닭-달걀**: 템플릿 bootstrap은 runtime pin(SHA·버전)을 요구하는데 첫 릴리스 전엔 값이 없음 | 첫 릴리스 전까지 `--dev`(editable) 경로만 사용, MEM-19/템플릿 인수는 첫 tag 이후 검증 |
| C12 | 비공개 원본 repo면 파생 repo 사용자도 원본 읽기 권한 필요(§3) | D3: Public |

---

## 3. 기술 타당성·위험

| 위험 | 등급 | 대응 |
|---|---|---|
| **리뷰어 격리**(L0/L1: 자동 지침·memory·MCP·HOME 차단 + 로그인 인증 유지) | 높음 | Claude `--bare`는 OAuth를 끄고 API key를 강제 → 구독 로그인과 충돌. Step 0에서 `--setting-sources`·`--strict-mcp-config`·임시 HOME/`CODEX_HOME`·canary fixture로 실측. 실패 시 `unverified`로 표시하고 fake |
| 읽기 전용·네트워크 차단 강제 | 중 | Codex `-s read-only`(Seatbelt), Claude sandbox 설정 + `--tools` 제한. 실측 결과를 doctor의 `enforced/unavailable/unverified`로 |
| Gemini(agy) 무인 호출·구조화 출력·결과의 실제 model/effort 보고 | 중 | `agy -p --output-format json --json-schema` 실측. 실패 시 사용자 수동 submit 경로(설계서 §4.1 fallback) |
| 대화형 TUI 리드(interactive controller)의 재개·다음 명령 유도 | 중 | MVP는 `headless` 우선, interactive는 관찰 + `next_command` 표시만 |
| 범위가 매우 큼(30+ 모듈, 50+ 인수 시나리오) | 높음 | 아래 Phase를 각각 독립 실행·테스트 가능하게, fake adapter 우선. 각 Phase 종료 시 Test Results에 실측/fake/미검증 구분 |
| 비용·외부 전송 | 중 | Step 0/1·평가의 실제 호출은 사전 승인 예산 안에서만, 무해한 canary fixture만 전송 |
| Slack | 낮음(기술)/환경 의존 | Socket Mode(slack-sdk) 구현은 표준. 실제 검증은 테스트 워크스페이스 필요 |
| 한국어 FTS | 낮음 | FTS5 trigram 사용 가능 확인. 2글자 한국어 질의는 trigram 미매칭 → unicode61 + trigram 병행 fixture |
| 결정 커밋(§3.1 worktree/`update-ref`/`commit --only`) | 중 | git 동작을 임시 repo fixture로 전 경우 테스트 |
| **프로세스 소유권·SQLite 동시 쓰기**(flow 클라이언트, long-poll, Slack bridge, watch) | 중 | 단일 supervisor(worker) 프로세스가 모델 subprocess를 소유 → `flow` 클라이언트가 종료돼도 job 고아화 없음. SQLite WAL + `busy_timeout` |
| 상태 기계 조합 폭발 | 중 | run 상태 전이표는 A/B 행부터, C의 task 상태와 질문 상태는 별도 테이블(설계서 요구와 일치) |
| 2-repo 운영 비용 | 낮음 | 템플릿+런타임 동시 변경은 항상 "maestro 커밋 → maestro-template pin 갱신" 2단계. 템플릿 CI는 첫 maestro tag 전까지 비활성(빨간 CI 방치 금지) |

---

## 4. 통합 구현 계획 (Phase ↔ 설계서 Step ↔ Memory M)

각 Phase는 독립 테스트(`pytest`, 네트워크 없음) + 실행 가능한 데모를 남기고, `docs/TEST_RESULTS.md`에 **real / fake / unverified** 구분 기록. Phase 완료마다 Codex 독립 리뷰(Phase 1 이후 가능) 요청.

| Phase | 내용 | 설계서 | 통과 기준 |
|---|---|---|---|
| **P0 repo 초기화** | 이 디렉터리 `git init`(main), `.gitignore`(`/docs/MULTI_LLM_ORCHESTRATION_TEMPLATE_SPEC.md`, `/docs/ADAPTIVE_SEMANTIC_MEMORY_SYSTEM_SPEC.md`, `.maestro/`, `.DS_Store`, `.venv/`, `__pycache__/`, 로컬 설정·인증 부산물). 개발 문서: README, AGENTS.md, CLAUDE.md(→AGENTS.md 참조), `docs/PROJECT_OVERVIEW.md`, `ARCHITECTURE.md`, `IMPLEMENTATION_PLAN.md`(이 계획), `CURRENT_STATE.md`, `TEST_RESULTS.md`, `decisions/ADR-0001-*.md`(D1~D4, C1~C12), `handoffs/`. `../maestro-template`은 P4 끝에서 생성(그 전엔 불필요) | §3 | `git check-ignore -v`로 두 spec 제외, `git ls-files`에 spec 없음 |
| **P1 CLI 실측 + 수동 기준선** | 임시 fixture repo에서 claude/codex/agy 각각: headless 구조화 출력, model/effort 지정·보고, session resume, 읽기 전용·네트워크 거부, canary 격리, 위임 관찰, Bash 타임아웃·백그라운드 알림. 그다음 동일 회귀 fixture로 Claude→Codex, Codex→Claude 수동 교차 리뷰 | Step 0, Step 1 | `docs/decisions/`에 CLI·버전·모델별 지원 표, 재현 스크립트(`scripts/step0/`)는 이후 doctor 테스트로 이전 |
| **P2 Core runtime + Memory interface** | runtime 패키지 골격, SQLite 상태·이벤트, run 상태 전이표(§4.4 표를 그대로 데이터로), `flow new/attach-request/attach-answer/submit/status`, brief v2·plan v3 JSON Schema, models.yaml/role-policy 로딩·snapshot·해시, fake adapter. `memory-interface` 패키지(타입·Protocol·오류·contract fixture) + FakeProvider | Step 2 일부, M0 | 전이표 허용/거부 전수 테스트, contract fixture 통과 |
| **P3 FileMemoryProvider** | semantic-memory 패키지: source registry(Git SHA 고정), snapshot, scope/grant 선필터, FTS5(unicode61+trigram), exact refs, get_related(명시 링크), proposal/outbox, 멱등 키 | M1 | MEM-01~10, 12, 17(해당분), 19(dev 경로) |
| **P4 Orchestration + Context Routing + A/B** | packets(L0~L3, 비밀 제외, manifest 해시), context_routing, memory_bridge, routing·fallback·invocation 기록, workspace(worktree·diff 범위 검사), review job(유일 키, long-poll `--wait`), respond, 결정 커밋(§3.1), claude/codex/agy 실제 adapter(P1에서 검증된 옵션만), `flow demo --fake --execution claude_lead|codex_lead` | Step 2 | 새 clone에서 A·B가 fake로 리뷰까지 완료, 동일 job 재개 시 중복 호출 0 |
| **P5 Slack HITL + iTerm2** | 질문함·분류(document/delegate/human), Slack bridge(Socket Mode, 버튼, thread_ts, 영속 수신/발신 큐, 멱등), 60분 보고(fake clock), `dev/start`(tmux 세션 + `tmux -CC`, 4 영역 + 보조 window), `flow watch` | Step 3 | §7 "질문 세 건/Slack 한 건", 중복·오래된 답 시나리오를 fake로 통과; 실제 DM 왕복은 워크스페이스 준비 시 |
| **P6 Dual-Lead C + Independent Review** | C 병렬(작업별 worktree, `flow ready`, 통합 담당자, 양방향 리뷰), 위임 기록·worker 범위 검사, review-policy(위험 기반 slot), dual-perspective, two-pass blind(initial/reveal/reconciliation) | Step 4 | §7 동등성·통합 인수 테스트(fake), 격리 실측 결과 반영 |
| **P7 Carbon·Hydrogen** | specialists job(advisor/writer/operations), claims.json 주장-근거, 문서 게이트(양쪽 독립 리뷰·해시 무효화), Hydrogen 보고 초안 + 실행기 수치 대조, fallback 승인 | Step 5 | §7 역할 routing 인수 테스트(fake) + 실측 가능한 범위 |
| **P8 Hierarchical Memory** | semantic tree·증분 insert·bounded beam + lexical fallback·trace, Hydrogen 분류(선택), ACL 분리 요약 | M2 | MEM-10(File↔Tree 동일 contract), 11, 13 |
| **P9 평가·통합 검증** | M5 B vs D 비교 harness(동일 corpus·예산, raw 결과·null 사유), 복구·범용성(파생 repo 2개: 작은 앱 + 작은 수치실험), GitHub 템플릿 인수(원격은 승인 후) | M5, Step 6 | MEM-18, MVP 인수 기준 체크리스트 |

후속(범위 밖): M3 Graph, M4 Evolution, M6 SABER, 모드 D/E.

**첫 인도 범위 = P0~P4** (`flow demo --fake --execution claude_lead|codex_lead` 완료). P1 실측 결과로 P5~P9 계획을 다시 세워 재승인받는다. P8·P9는 설계서상 확장 릴리스 성격(§7 Memory 병행 계획)이라 MVP 임계 경로 밖.

**Phase 순서 근거(C4)**: Step 3의 통과 기준 "한 번의 승인으로 정확한 작업이 한 번 재개"는 리뷰 예산 소진/`needs_user` → `needs_decision` → 체크포인트 재개가 있어야 성립 → 리뷰 루프가 Slack보다 먼저 필요. 질문함 + fake Slack은 P4에 함께 넣음.

**P1 비용 통제**: 실측 호출은 effort `low`, Claude `--max-budget-usd` 상한, 호출별 로그를 승인 예산과 대조. 전송 데이터는 무해한 canary fixture만(설계서·개인 자료 전송 없음).

---

## 5. 초기 저장소·패키지 구조

(D1 반영: 왼쪽 = `maestro-template` repo, 오른쪽 = `maestro` repo)

```text
maestro-template (GitHub 템플릿)              maestro (런타임 패키지 + 개발 문서)
├── README.md  AGENTS.md  CLAUDE.md           ├── README.md  AGENTS.md  CLAUDE.md   # Maestro 개발용
├── docs/memory/{PROJECT,ARCHITECTURE,        ├── pyproject.toml                    # maestro-runtime
│   ROADMAP,CURRENT_STATE}.md, knowledge/,    ├── src/maestro/
│   lessons/   (빈 골격)                       │   ├── cli.py runs.py routing.py model_registry.py
├── docs/decisions/  docs/handoffs/  (빈)      │   ├── packets.py context_routing.py memory_bridge.py
├── dev/{bootstrap,start,flow}                │   ├── review_routing.py specialists.py integration.py
├── orchestration/                            │   ├── workspace.py questions.py reporting.py metrics.py
│   ├── config.toml models.yaml               │   ├── slack_bridge.py terminal.py decisions.py
│   ├── {memory,context,review,role}-policy.yaml │ └── adapters/{fake,claude,codex,antigravity}.py
│   ├── slack-app-manifest.yaml               ├── schemas/  (brief v2, plan v3, finding, delegation, …)
│   ├── prompts/ schemas/ examples/acceptance/├── packages/memory-interface/  (pyproject, src, tests/contract)
├── .claude/agents/  .codex/agents(P1 검증 후)├── packages/semantic-memory/   (pyproject, src, tests/)
└── .gitignore                                ├── tests/  scripts/step0/
                                              ├── docs/ PROJECT_OVERVIEW ARCHITECTURE IMPLEMENTATION_PLAN
                                              │        CURRENT_STATE TEST_RESULTS decisions/ handoffs/
                                              └── .gitignore
```

- 의존성 최소화: stdlib(`sqlite3`, `tomllib`, `subprocess`, `hashlib`, `json`) 우선. 외부 의존은 `PyYAML`(`safe_load`, spec이 YAML 설정 요구), `fastjsonschema`(순수 Python; 스키마를 CLI `--json-schema`/`--output-schema`에도 그대로 넘기므로 로컬 검증 필수), `slack-sdk`(P5, optional extra, 내장 Socket Mode), 테스트 `pytest`.
- 환경: `python3 -m venv` (stdlib) — uv는 선택. 지원 Python ≥3.11, 로컬 테스트는 3.12와 3.14.
- 로컬 개발: `maestro`(이 디렉터리)에서 대부분 작업, `../maestro-template`은 `./dev/bootstrap --dev ../maestro`로 editable 연결.

---

## 6. 개발 프로세스

- **Subagent 활용**: P2 이후 독립 모듈(예: memory-interface vs runtime state machine, Slack bridge vs terminal)을 파일 소유권을 명시해 병렬 위임 → 결과는 직접 diff·테스트로 검증.
- **독립 검토**: Codex 플러그인(`/codex:review`, `codex:rescue`)으로 Phase별 설계·구현 리뷰 — 외부 전송이므로 예산 승인 범위 내.
- **아키텍처 반론**: 주요 ADR마다 별도 맥락 에이전트에 반론·대안 검토 요청, 결과를 ADR에 기록.
- **기록**: 결정 → `docs/decisions/ADR-NNNN-*.md` + 개별 커밋; Phase 종료 → `CURRENT_STATE.md`, `TEST_RESULTS.md`, `handoffs/` 갱신. push·GitHub 설정은 사용자 승인 후.

---

## 7. 사용자 결정 (2026-12-16 확정)

| 결정 | 선택 | 계획 반영 |
|---|---|---|
| D1 저장소 구조 | **두 repo로 분리** (설계서 §3의 2-브랜치에서 의도적 이탈, ADR-0001에 기록) | `maestro` = 런타임 + memory 패키지 + Maestro 개발 문서(이 디렉터리, 기본 브랜치 `main`). `maestro-template` = GitHub 템플릿 repo(형제 디렉터리 `../maestro-template`). 템플릿의 `orchestration/config.toml [runtime]`가 `maestro`의 Git URL + 전체 SHA를 pin. 설계서의 "runtime 브랜치" 언급은 모두 "maestro repo"로 읽음 |
| D2 Codex 기본 모델 | **gpt-6.3-astra** | `models.yaml` registry `astra.model_id = gpt-6.3-astra`(Step 0 검증 후 확정) |
| D3 공개 범위 | **Public** | 두 repo 모두 public 예정. 생성·push·Template 설정은 별도 승인 후 |
| D4 실측 예산 | **소규모 승인** | effort low 위주, 세 CLI 합 약 30~50회, Claude 호출당 `--max-budget-usd` 상한, canary fixture만 전송. 초과 필요 시 재질문 |

D1에 따른 변경: C2 해결(개발 문서는 `maestro` repo에만, 템플릿 docs는 빈 골격). C9는 "runtime/ = maestro repo 루트". 두 spec 경로는 **두 repo 모두** `.gitignore`에 추가(템플릿에는 spec이 없지만 사용자가 같은 위치에 둘 수 있으므로). CI는 각 repo의 일반 `main` 기준, 템플릿 CI는 첫 `maestro` tag 이후 활성화.

---

## Verification

- P0: `git check-ignore -v docs/MULTI_LLM_ORCHESTRATION_TEMPLATE_SPEC.md docs/ADAPTIVE_SEMANTIC_MEMORY_SYSTEM_SPEC.md`, `git ls-files`에 spec 없음, 첫 커밋에 문서 골격 + ADR-0001.
- P1: `scripts/step0/*` 재실행으로 지원 표 재현, 결과 ADR 커밋.
- P2~P9: 각 패키지 `pytest`(네트워크 차단), `./dev/flow demo --fake --execution {claude_lead,codex_lead,parallel}`, spec 파일을 제거한 별도 clone에서 동일 테스트 통과(MEM-19).

---

## 7. P5~P9 재계획 (2026-12-16, **승인됨 2026-12-16**: 순서·P10 이동, P5 실제 호출 약 20회. P8·P9 호출 예산은 단계별로 별도 승인)

### 7.1 재계획의 근거
- **P0~P4는 fake로만 완료.** 실제 Claude/Codex/agy 호출 경로는 막혀 있다. 모델별 `effort_map`이 없고 실측 안 된 옵션 조합 5개가 있다(ADR-0005 A2·A4). MVP 인수 기준은 "실제 CLI로 두 방향 구현·검토"이므로, 실제 adapter 활성화를 가장 앞에 둔다.
- **P1 실측(ADR-0002)에서 제약이 확인됐다.** agy는 프로젝트 AGENTS.md/GEMINI.md를 항상 로드한다. 실제 model을 보고하는 CLI는 Claude뿐이고, effort를 보고하는 CLI는 없다. Codex 격리에는 임시 `CODEX_HOME`이 필요하다.
- **보류된 범위(ADR-0005 R5·R8):**
  - 명령: `doctor`, `start`, `watch`, `ask`, `questions`, `report`, `specialists`, `cancel`
  - 모드 C
  - review reveal/reconciliation
- **`maestro-template` 저장소(ADR-0001 D1)를 아직 만들지 않았다.**
- **Slack 토큰·앱이 없다.** 실제 DM 왕복은 사용자가 워크스페이스와 앱을 준비해야 가능하다.
- **실제 호출 예산:** 승인된 30~50회 중 약 31회를 썼다(P1 27회, Codex 리뷰 4회).

### 7.2 Phase 표

| Phase | 내용 | 통과 기준 | 실제 호출 |
|---|---|---|---|
| **P5 실제 adapter 활성화 + doctor** | `models.yaml` `effort_map` 스키마와 검증(ADR)을 추가한다. `scripts/step0` 실측을 `flow doctor`로 옮긴다(역할별 쓰기/네트워크 거부, 격리 canary, `enforced/unavailable/unverified` 표시). 미검증 조합 5개를 실측한다. canary fixture로 A·B를 실제 CLI에서 1회씩 끝까지 돌린다(`flow demo --real`). 결과는 real로 표시한다 | doctor가 역할별 검사 증거를 남긴다. A·B 실제 실행 각 1회가 `done`이고, 리뷰한 SHA와 최종 SHA가 같다. 실패 조합은 미지원으로 기록하고 fake로 대체한다 | **약 20회** (effort low, Claude 호출당 `--max-budget-usd` 상한) |
| **P6 HITL: 질문함 + Slack(fake 우선) + 터미널** | `flow ask/questions/decide --question`, 문서·위임·사람 분류(Neon은 fake, 실제는 P8), 질문별 대기와 재개 키, fake Slack bridge(이벤트 fixture, 버튼, `thread_ts`, 영속 수신·발신 큐, 멱등), `flow report`(fake clock, 60분), `flow watch`, `dev/start`(tmux 세션 + `tmux -CC`, 4개 영역), `cancel` | §7 "질문 세 건/Slack 한 건", "중복·오래된 답", "정기 보고", "Slack 단절과 복구"를 fake로 통과한다. 창을 다시 열어도 호출이 늘지 않는다 | 0회. 실제 Slack 왕복은 사용자가 앱을 만들면 별도로 진행 |
| **P7 모드 C + 위험 기반 리뷰** | 작업별 worktree 병렬, `flow ready --task`, 통합 담당자와 통합 worktree, 양방향 교차 리뷰, 위임 기록과 worker 범위 검사 연결, `review-policy.yaml`(위험 → slot), dual-perspective, two-pass blind(initial → reveal → reconciliation), 부모·자식 범위 검사 | §7 "두 리드의 동등성과 통합" 인수 테스트와 "Dual-perspective, Two-pass"를 fake로 통과한다. 다단계 required slot 거부(R5′)를 실제 실행으로 대체한다 | 0회(fake). C 실제 실행 1회는 P9 평가에 포함 |
| **P8 Gemini 역할: Neon·Carbon·Hydrogen** | antigravity adapter의 `effort_map`(모델 ID 접미사)을 설정한다. agy는 프로젝트 지침 파일을 로드하므로 materialized packet 디렉터리에서만 실행한다. Neon 질문 분류와 보고 요약, Carbon 자문과 학술 작성(`claims.json`, 문서 게이트), Hydrogen 운영 초안 + 실행기 수치 대조, fallback 승인, `flow specialists` | §7 "역할별 routing·전문 모델" 인수 테스트를 fake로 통과하고, 각 역할 실제 호출 1~2회로 구조화 출력과 격리를 확인한다 | **약 10회** |
| **P9 템플릿 저장소 + 평가** | `maestro-template` 저장소(공개, 생성은 별도 승인)와 `dev/bootstrap`·`dev/flow`·pin(`[runtime]` rev/version), `--dev` 덮어쓰기, 파생 repo 2개(작은 앱 + 작은 수치실험)로 실제 실행, `metrics.json`, README에 real/fake/unverified 정리 | "패키지 업그레이드" 인수 테스트를 통과하고, 템플릿으로 만든 새 repo에서 첫 실행을 재현한다. MVP 인수 기준 체크리스트를 채운다 | **약 15회** |

### 7.3 MVP 범위 밖으로 옮기는 것
- **원래 P8 Hierarchical Memory(M2)와 원래 P9의 M5 비교 harness.** 설계서 §7 "Memory 병행 계획"이 확장 릴리스로 분류하고 MVP 배포를 막지 않는다. 그래서 P9 뒤의 **P10(선택)**으로 옮긴다.
- 그 밖에 M3 Graph, M4 Evolution, M6 SABER, 모드 D/E는 그대로 범위 밖이다.

### 7.4 진행 원칙 (변경 없음)
- Phase마다 테스트, 데모, `TEST_RESULTS`(real/fake/unverified), Codex 독립 리뷰, ADR, CURRENT_STATE와 handoff 갱신을 남긴다.
- 원격 push, 새 저장소 생성, Slack 앱 생성, 승인 예산을 넘는 실제 호출은 각각 별도 승인을 받는다.
- 실제 호출에는 무해한 canary fixture만 보내고, 비공개 spec과 개인 자료는 보내지 않는다.
