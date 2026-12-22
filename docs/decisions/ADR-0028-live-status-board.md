# ADR-0028: The status pane is a live, read-only board

- Status: accepted (2026-12-23, requested by the human)
- Scope: `flow status RUN --watch [--once]`, the status pane of `start --run`. Plain `status` and `questions` keep their JSON; the studio is unchanged.

## Problem
`start --run` typed `status RUN && questions RUN` once into its fourth pane. The pane showed two large JSON documents as they were when the window opened: a run that finished or asked a question later still looked as it did at the start.

## Decision
1. `status RUN --watch` prints a short Korean summary for a person: state and last change, why the run is parked, the review round and each review job, open questions with their options, and the command to run next. It looks once a second, redraws only when something changed, and ends when the run is done or cancelled. `--once` prints it once.
2. It only reads. `status` reconciles (it records a dead review worker and may interrupt the run); the board does not, and shows such a worker as "작업 프로세스가 없음". It never starts, answers or drives anything.
3. Text from models and people is stripped of control characters and secrets, and shortened.
4. The pane runs this command. `start` types it only when it creates the window, so attaching again starts nothing.

## Limits
- A window opened by an older version keeps its old pane; close it and run `start --run` again, or type the command there.
- The board does not know whether a drive is running, so it names the `drive` command conditionally ("실행이 멈춰 있으면").

## Amendment (2026-12-23, after an independent code review)
`status --watch`, `tail` and `watch` open the state DB read-only (`store.connect_readonly`, SQLite `mode=ro`): they never create, upgrade or change it, and a project without state gets the error `no_state`. SQLite may still create its empty `-shm`/`-wal` side files next to an existing DB, as for any reader.
