# Test Results

Each entry lists date, commit, command, and the result labelled **real** (installed CLI or service), **fake** (fake adapter or fixture), or **unverified**.

| Date | Phase | Check | Kind | Result |
|---|---|---|---|---|
| 2026-12-16 | P0 | `git check-ignore -v` on both private spec paths | real | pass: both ignored by `.gitignore` lines 2–3 |
| 2026-12-16 | P0 | `git ls-files` contains no private spec | real | pass |
| 2026-12-16 | pre-P1 | SQLite 3.53.4 FTS5 + `trigram` tokenizer (`python3`) | real | pass |
