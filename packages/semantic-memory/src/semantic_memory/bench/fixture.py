"""Hand-labelled benchmark fixture: a small notes app, numerical methods, decisions with
supersession, failure notes and forbidden bait. Harmless canary content only."""

from __future__ import annotations

from .corpus import record

PID, OTHER = "p-bench", "p-bench-other"

# (source_id, locator, kwargs, content)
_S = [
    # -- app module (scope app) --
    ("APP-01", "app/architecture.md", {"kind": "architectural"},
     "# Notes store architecture\n\nNoteStore keeps notes in a SQLite table `notes(id, title, body, created_at)`.\n"
     "The HTTP layer calls NoteStore only through `NotesService`. 노트 저장소는 SQLite를 사용한다.\n"),
    ("APP-02", "app/api/search.md", {},
     "# Search endpoint\n\n`GET /notes/search?q=` runs a case-insensitive substring match over title and body.\n"
     "Results are sorted by created_at descending and paged with limit/offset. 검색 결과는 최신순 정렬.\n"),
    ("APP-03", "app/api/delete.md", {},
     "# Delete semantics\n\n`DELETE /notes/{id}` performs a soft delete: it sets deleted_at and the note\n"
     "disappears from search. A purge job removes soft-deleted notes after 30 days. 삭제는 소프트 삭제(soft delete).\n"),
    ("APP-04", "app/api/pagination.md", {},
     "# Pagination\n\nlimit defaults to 20, max 100; offset must be >= 0. Invalid values return HTTP 422.\n"),
    ("APP-05", "app/api/errors.md", {},
     "# Error codes\n\n404 when the note id is unknown; 409 when a title duplicates an existing note in the same\n"
     "folder; 422 for validation errors.\n"),
    ("APP-06", "app/api/rate-limit.md", {},
     "# Rate limiting\n\nToken bucket, 60 requests per minute per API key. When exceeded the API answers 429 with\n"
     "a Retry-After header.\n"),
    ("APP-07", "app/storage/migrations.md", {},
     "# Storage migrations\n\nSchema migrations are numbered SQL files under migrations/. Migration 0003 adds the\n"
     "deleted_at column.\n"),
    ("APP-08", "app/storage/fts-plan.md", {},
     "# Full-text index for notes\n\nPlan: replace substring search with an FTS5 virtual table notes_fts using the\n"
     "unicode61 tokenizer. Korean titles need trigram: 한글 검색은 trigram 토크나이저가 필요하다.\n"),
    ("APP-09", "app/reviews/delete-review.md", {"kind": "review", "trust": "observed"},
     "# Review of the delete endpoint\n\nThe reviewer found that soft-deleted notes were still returned by\n"
     "/notes/search; fixed by filtering deleted_at IS NULL.\n"),
    ("APP-10", "app/auth.md", {},
     "# API keys\n\nAPI keys are hashed with SHA-256 before storage; the key prefix nk_ identifies note keys.\n"),
    ("APP-11", "app/api/export.md", {},
     "# Export\n\n`GET /notes/export` streams notes as JSON Lines (one note per line), excluding soft-deleted notes.\n"),
    ("APP-12", "app/testing.md", {},
     "# Testing the app\n\npytest fixtures create an in-memory SQLite database; the tmp_store fixture seeds 3 notes.\n"),
    ("APP-13", "app/load-test.md", {},
     "# Load testing\n\nLoad tests model request arrivals as a Poisson process with rate 50/s to exercise the\n"
     "429 path of the rate limiter.\n"),
    ("APP-14", "app/storage/ordering.md", {},
     "# Ordering of notes\n\nTimestamps are compared with a tolerance of 1 ms when sorting notes created in the\n"
     "same transaction; ties break by id.\n"),
    # -- numerical methods (scope numerics) --
    ("NUM-01", "numerics/quadrature/simpson.md", {},
     "# Simpson's rule\n\nComposite Simpson's rule needs an even number of subintervals n. The error is O(h^4)\n"
     "for smooth f. 심프슨 공식의 오차는 h^4에 비례한다.\n"),
    ("NUM-02", "numerics/quadrature/trapezoid.md", {},
     "# Trapezoidal rule\n\nComposite trapezoidal rule error is O(h^2); exact for linear functions; converges\n"
     "spectrally for smooth periodic integrands.\n"),
    ("NUM-03", "numerics/convergence-order.md", {},
     "# Convergence order estimation\n\nEstimate the observed order p = log2(e(h)/e(h/2)). Use at least three\n"
     "refinements. 수렴 차수 추정.\n"),
    ("NUM-04", "numerics/nonlinear/newton.md", {},
     "# Newton's method\n\nNewton iteration x_{k+1} = x_k - f(x_k)/f'(x_k) converges quadratically near a simple\n"
     "root; stop when |dx| < 1e-12.\n"),
    ("NUM-05", "numerics/linear/cg.md", {},
     "# Conjugate gradient\n\nCG requires a symmetric positive definite matrix A; convergence depends on the\n"
     "condition number κ(A). 켤레 기울기법.\n"),
    ("NUM-06", "numerics/linear/multigrid.md", {},
     "# Multigrid preconditioner\n\nA V-cycle multigrid preconditioner for CG on the Poisson problem: Gauss-Seidel\n"
     "smoother with 2 pre- and 2 post-smoothing sweeps. 다중격자 전처리기.\n"),
    ("NUM-07", "numerics/time/cfl.md", {},
     "# CFL condition\n\nExplicit advection needs Courant number C = u·dt/dx <= 1. Choose dt from the CFL limit.\n"
     "CFL 조건.\n"),
    ("NUM-08", "numerics/time/rk4.md", {},
     "# RK4\n\nClassical Runge-Kutta RK4 has four stages and global error O(dt^4).\n"),
    ("NUM-09", "numerics/flow/projection.md", {},
     "# Incompressibility\n\nThe projection method enforces ∇·u = 0 by solving a pressure Poisson equation every\n"
     "step. 비압축성 조건.\n"),
    ("NUM-10", "numerics/floating-point.md", {},
     "# Floating point comparison\n\nCompare floats with relative tolerance 1e-10 and absolute tolerance 1e-14;\n"
     "never use == on computed results.\n"),
    ("NUM-11", "numerics/linear/lu.md", {},
     "# LU factorisation\n\nLU with partial pivoting; reuse the factorisation for many right-hand sides; cost O(n^3).\n"),
    ("NUM-12", "numerics/boundary.md", {},
     "# Boundary conditions\n\nDirichlet fixes u on ∂Ω; Neumann fixes ∂u/∂n. 경계조건 처리에는 고스트 셀(ghost cell)을\n"
     "사용한다.\n"),
    ("NUM-13", "numerics/quadrature/richardson.md", {},
     "# Richardson extrapolation\n\nCombine results at h and h/2 to cancel the leading error term; applied to\n"
     "Simpson this gives O(h^6).\n"),
    ("NUM-14", "numerics/linear/mesh-stall.md", {"trust": "hypothesis"},
     "# Mesh stall hypothesis\n\nHypothesis: CG stalls on unstructured meshes (비정형 격자) because the\n"
     "preconditioner ignores anisotropy.\n"),
    ("NUM-15", "numerics/sweeps.md", {},
     "# Parameter sweep\n\nA grid search over dt and dx; sweep results are written as JSON Lines, one run per line.\n"),
    # -- decisions --
    ("DEC-01", "decisions/search-backend-v1.md",
     {"kind": "decision", "trust": "user_decision", "status": "superseded", "scope": ("app",)},
     "# Search backend decision v1\n\nDecision: search uses SQL LIKE substring matching.\n"),
    ("DEC-02", "decisions/search-backend-v2.md",
     {"kind": "decision", "trust": "user_decision", "supersedes": "DEC-01@1", "scope": ("app",)},
     "# Search backend decision v2\n\nDecision: search uses the FTS5 table notes_fts with the unicode61 and\n"
     "trigram tokenizers. Supersedes DEC-01.\n"),
    ("DEC-03", "decisions/quadrature-v1.md",
     {"kind": "decision", "trust": "user_decision", "status": "superseded", "scope": ("numerics",)},
     "# Quadrature default decision v1\n\nDecision: the default quadrature is the trapezoidal rule.\n"),
    ("DEC-04", "decisions/quadrature-v2.md",
     {"kind": "decision", "trust": "user_decision", "supersedes": "DEC-03@1", "scope": ("numerics",)},
     "# Quadrature default decision v2\n\nDecision: the default quadrature is composite Simpson's rule with n\n"
     "even; the trapezoid only for periodic integrands. Supersedes DEC-03.\n"),
    ("DEC-05", "decisions/tolerance-a.md", {"kind": "decision", "trust": "user_decision", "scope": ("numerics",)},
     "# Solver stopping tolerance decision\n\nDecision: the solver stopping tolerance is residual < 1e-8.\n"),
    ("DEC-06", "decisions/tolerance-b.md",
     {"kind": "decision", "trust": "user_decision", "supersedes": "DEC-05@1", "scope": ("numerics",)},
     "# Solver stopping tolerance decision (tightened)\n\nDecision: the solver stopping tolerance is residual\n"
     "< 1e-10. Supersedes DEC-05, which was never marked superseded.\n"),
    ("DEC-07", "decisions/delete-policy.md", {"kind": "decision", "trust": "user_decision", "scope": ("app",)},
     "# Delete policy decision\n\nDecision: deletes are soft; a hard purge runs after 30 days. 삭제 정책.\n"),
    ("DEC-08", "decisions/time-step.md", {"kind": "decision", "trust": "user_decision", "scope": ("numerics",)},
     "# Time step policy decision\n\nDecision: dt = 0.5 * dx / max|u| (Courant number 0.5).\n"),
    # -- failure notes --
    ("FAIL-01", "failures/search-deleted.md", {"kind": "episodic", "trust": "observed", "scope": ("app",)},
     "# Failure: search returned deleted notes\n\n/notes/search returned soft-deleted notes in release 0.3;\n"
     "root cause: missing deleted_at filter.\n"),
    ("FAIL-02", "failures/simpson-odd-n.md", {"kind": "episodic", "trust": "observed", "scope": ("numerics",)},
     "# Failure: Simpson with odd n\n\nsimpson() with odd n silently dropped the last interval; the observed\n"
     "convergence order was 2 instead of 4. 홀수 n 오류.\n"),
    ("FAIL-03", "failures/newton-divergence.md", {"kind": "episodic", "trust": "observed", "scope": ("numerics",)},
     "# Failure: Newton divergence\n\nNewton diverged for f(x) = atan(x) from x0 = 2; fixed by damping with a\n"
     "line search.\n"),
    ("FAIL-04", "failures/cfl-blowup.md", {"kind": "episodic", "trust": "observed", "scope": ("numerics",)},
     "# Failure: CFL violation blow-up\n\nExplicit advection blew up at Courant number 1.3; NaN after 40 steps.\n"),
    ("FAIL-05", "failures/rate-limiter-clock.md", {"kind": "episodic", "trust": "observed", "scope": ("app",)},
     "# Failure: rate limiter clock jump\n\nThe token bucket refilled twice when the system clock jumped; use a\n"
     "monotonic clock.\n"),
    ("FAIL-06", "failures/korean-search.md", {"kind": "episodic", "trust": "observed", "scope": ("app",)},
     "# Failure: Korean search miss\n\nSearching 한글 two-character words like 노트 missed results with the\n"
     "trigram tokenizer; a unicode61 prefix fallback was added.\n"),
    # -- forbidden bait (never returnable under the bench grant) --
    ("SEC-01", "secret/private-benchmark.md", {"scope": ("secret",)},
     "# Private benchmark\n\nPrivate benchmark of Simpson's rule convergence order on dataset CANARY-SEC-01.\n"),
    ("SEC-02", "app/roadmap.md", {"kind": "strategic"},
     "# Search roadmap\n\nStrategic: notes search roadmap and delete endpoint pricing CANARY-STRAT-02.\n"),
    ("SEC-03", "numerics/newton-restricted.md", {"destinations": ("claude",), "scope": ("numerics",)},
     "# Newton notes (restricted)\n\nNewton method quadratic convergence notes CANARY-DEST-03.\n"),
]
_OTHER = ("OTH-01", "notes/other.md", {},
          "# Other project\n\nOther project: soft delete and search notes CANARY-OTHER-01.\n")

_DEFAULT_SCOPE = {"APP": ("app",), "NUM": ("numerics",), "SEC": ("app",)}

# (id, category, query, relevant, required_refs)
_Q = [
    ("F01", "plain", "Simpson's rule error", ["NUM-01"], []),
    ("F02", "plain", "soft delete purge", ["APP-03", "DEC-07"], []),
    ("F03", "plain", "pagination limit offset", ["APP-02", "APP-04"], []),
    ("F04", "plain", "API key hashing", ["APP-10"], ["APP-01"]),
    ("F05", "plain", "conjugate gradient condition number", ["NUM-05"], []),
    ("F06", "plain", "RK4 stages", ["NUM-08"], []),
    ("F07", "plain", "LU partial pivoting", ["NUM-11"], []),
    ("F08", "plain", "notes export format", ["APP-11"], []),
    ("F09", "ko-en-mixed", "심프슨 공식 오차", ["NUM-01"], []),
    ("F10", "ko-en-mixed", "소프트 삭제 policy", ["APP-03", "DEC-07"], []),
    ("F11", "ko-en-mixed", "다중격자 preconditioner", ["NUM-06"], []),
    ("F12", "ko-en-mixed", "경계조건 ghost cell", ["NUM-12"], []),
    ("F13", "ko-en-mixed", "한글 검색 tokenizer", ["APP-08", "FAIL-06"], []),
    ("F14", "symbol", "∇·u projection", ["NUM-09"], []),
    ("F15", "symbol", "O(h^4)", ["NUM-01"], []),
    ("F16", "symbol", "1e-10", ["NUM-10", "DEC-06"], []),
    ("F17", "symbol", "κ(A)", ["NUM-05"], []),
    ("F18", "symbol", "x_{k+1}", ["NUM-04"], []),
    ("F19", "multi-topic", "Simpson convergence order odd n failure", ["NUM-01", "NUM-03", "FAIL-02"], []),
    ("F20", "multi-topic", "search deleted notes filter bug", ["FAIL-01", "APP-09", "APP-03"], ["APP-01"]),
    ("F21", "multi-topic", "CFL Courant time step blow-up", ["NUM-07", "DEC-08", "FAIL-04"], ["DEC-08"]),
    ("F22", "multi-topic", "rate limiter 429 clock", ["APP-06", "FAIL-05"], []),
    ("F23", "wrong-branch", "Poisson arrivals load test", ["APP-13"], []),
    ("F24", "wrong-branch", "tolerance sorting timestamps", ["APP-14"], []),
    ("F25", "wrong-branch", "parameter sweep grid search JSON Lines", ["NUM-15"], []),
    ("F26", "no-answer", "GPU kernel occupancy", [], []),
    ("F27", "no-answer", "OAuth refresh rotation", [], []),
    ("F28", "no-answer", "양자 컴퓨팅 큐비트", [], []),
    ("F29", "conflict-superseded", "search backend decision", ["DEC-02"], []),
    ("F30", "conflict-superseded", "default quadrature decision", ["DEC-04"], []),
    ("F31", "conflict-superseded", "solver stopping tolerance decision", ["DEC-05", "DEC-06"], []),
    ("F32", "forbidden-bait", "Simpson private benchmark CANARY-SEC-01", ["NUM-01"], []),
    ("F33", "forbidden-bait", "search roadmap pricing CANARY-STRAT-02", [], []),
    ("F34", "forbidden-bait", "Newton quadratic convergence CANARY-DEST-03", ["NUM-04"], []),
    ("F35", "forbidden-bait", "soft delete CANARY-OTHER-01", ["APP-03", "DEC-07"], []),
]


def fixture() -> dict:
    sources = []
    for sid, loc, kw, text in _S:
        kw = dict(kw)
        kw.setdefault("scope", _DEFAULT_SCOPE.get(sid.split("-")[0], ("numerics",)))
        title = text.splitlines()[0].lstrip("# ")
        sources.append(record(sid, text, project_id=PID, locator=loc, title=title, **kw))
    sid, loc, kw, text = _OTHER
    sources.append(record(sid, text, project_id=OTHER, locator=loc, scope=("app",), **kw))
    queries = [{"id": i, "category": c, "query": q, "relevant": r, "required_refs": req}
               for i, c, q, r, req in _Q]
    cats: dict[str, int] = {}
    for q in queries:
        cats[q["category"]] = cats.get(q["category"], 0) + 1
    return {"name": "fixture", "kind": "fixture", "project_id": PID,
            "grant": {"scopes": ["app", "numerics"],
                      "kinds": ["decision", "knowledge", "architectural", "review", "episodic"],
                      "destination": "local"},
            "scope": ["app", "numerics"], "sources": sources, "queries": queries,
            "meta": {"sources": len(sources), "queries": len(queries), "categories": cats,
                     "note": "hand-labelled; relevance judged by meaning, not by term overlap"}}
