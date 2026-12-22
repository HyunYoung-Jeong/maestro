"""Read-only live views of a run: `maestro tail` (model calls) and `maestro status RUN --watch` (the board).

`maestro tail RUN --adapter NAME`: follow one provider's model calls in a run as they happen.

Every call writes its CLI's stdout to `.maestro/runs/<run>/**/attempts/<attempt>/stdout` with an
`adapter` file beside it. This follows the newest attempt of one adapter, switches when a newer one
starts, and prints one short line per event. Read-only: it never changes run state or starts a call.
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path

from . import questions, reviews, store
from .questions import redact
from .runs import TERMINAL

WIDTH = 160


def _short(text, width: int = WIDTH) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= width else text[:width - 1] + "…"


def _claude(ev: dict) -> list[str]:
    kind = ev.get("type")
    if kind == "system" and ev.get("subtype") == "init":
        return [f"session started ({ev.get('model')})"]
    if kind == "result":
        ok = ev.get("subtype") == "success" and ev.get("is_error") is False
        cost = ev.get("total_cost_usd")
        tail = f" ${cost:.4f}" if isinstance(cost, (int, float)) else ""
        return [f"{'done' if ok else 'FAILED: ' + str(ev.get('subtype'))} ({ev.get('num_turns')} turns{tail})"]
    if kind not in ("assistant", "user"):
        return []
    out = []
    for block in (ev.get("message") or {}).get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and kind == "assistant":
            out.append(_short(block.get("text", "")))
        elif block.get("type") == "tool_use":
            out.append(_short(f"> {block.get('name')} {json.dumps(block.get('input'), ensure_ascii=False)}"))
        elif block.get("type") == "tool_result":
            out.append(f"  < {'error' if block.get('is_error') else 'ok'}")
    return out


def _codex(ev: dict) -> list[str]:
    kind, item = ev.get("type"), ev.get("item") or {}
    if kind == "thread.started":
        return ["session started"]
    if kind == "turn.completed":
        return [f"done ({(ev.get('usage') or {}).get('output_tokens', '?')} output tokens)"]
    if kind in ("turn.failed", "error"):
        return [_short(f"FAILED: {ev.get('error') or ev.get('message') or ev}")]
    if not isinstance(item, dict):
        return []
    t = item.get("type")
    if t == "command_execution":
        if kind == "item.started":
            return [_short(f"$ {item.get('command')}")]
        if kind == "item.completed":
            return [f"  exit {item.get('exit_code')}"]
    if kind == "item.completed" and t == "agent_message":
        return [_short(("answer: " if item.get("phase") == "final_answer" else "") + item.get("text", ""))]
    if kind == "item.completed" and t:
        return [_short(f"[{t}] {json.dumps({k: v for k, v in item.items() if k not in ('id', 'type')}, ensure_ascii=False)}")]
    return []


FORMATTERS = {"claude": _claude, "codex": _codex}


def render(adapter: str, line: str) -> list[str]:
    """One stdout line -> display lines (secrets redacted). Non-JSON lines, and events whose shape the
    formatter does not expect, are shown as they are."""
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return [redact(_short(line))] if line.strip() else []
    fmt = FORMATTERS.get(adapter)
    try:
        lines = fmt(ev) if fmt and isinstance(ev, dict) else [_short(line)]
    except (AttributeError, TypeError, ValueError):
        lines = [_short(line)]
    return [redact(x) for x in lines]


def _started(d: Path) -> float | None:
    try:
        return (d / "adapter").stat().st_mtime
    except OSError:
        return None


def attempts(run_dir: Path, adapter: str) -> list[Path]:
    """This adapter's attempt dirs in the run, oldest first (files may vanish while we look)."""
    found = []
    for marker in run_dir.glob("**/attempts/*/adapter"):
        try:
            if marker.read_text("utf-8").strip() == adapter and (t := _started(marker.parent)) is not None:
                found.append((t, str(marker.parent), marker.parent))
        except OSError:
            continue
    return [d for _, _, d in sorted(found)]


def label(run_dir: Path, attempt: Path) -> str:
    """e.g. `lead T-1` or `review T-1 R-1 initial` from the attempt's place in the run dir."""
    parts = attempt.relative_to(run_dir).parts[:-2]  # drop attempts/<id>
    if parts and parts[0] == "reviews":  # reviews/<scope>/<reviewer>/<slot>/<phase>/<job>
        return " ".join(["review", parts[1], *parts[3:5]])
    return " ".join(parts)


def follow(run_dir: Path, adapter: str, finished, out=print, poll_s: float = 0.5, once: bool = False) -> None:
    """Print every event of this adapter's attempts; keep following until `finished()` and everything
    written is shown. Each attempt keeps its own read position, so concurrent attempts lose nothing;
    a header marks each switch between attempts. `once`: show what exists now and return."""
    pos: dict[Path, int] = {}
    buf: dict[Path, bytes] = {}
    shown = None

    def emit(attempt: Path, lines: list[str]) -> None:
        nonlocal shown
        if attempt != shown:
            out(f"── {adapter} · {label(run_dir, attempt)} · {attempt.name} ──")
            shown = attempt
        for text in lines:
            out("  " + text)

    while True:
        stop = once or finished()  # read before the files, so nothing written before the end is lost
        for attempt in attempts(run_dir, adapter):
            new = attempt not in pos
            try:
                with open(attempt / "stdout", "rb") as f:
                    f.seek(pos.get(attempt, 0))
                    chunk = f.read()
            except OSError:  # not created yet, or removed
                chunk = b""
            pos[attempt] = pos.get(attempt, 0) + len(chunk)
            *complete, buf[attempt] = (buf.get(attempt, b"") + chunk).split(b"\n")
            lines = [t for raw in complete for t in render(adapter, raw.decode("utf-8", errors="replace"))]
            if stop and buf[attempt].strip():  # the run is over: an unfinished last line is shown too
                lines += render(adapter, buf[attempt].decode("utf-8", errors="replace"))
                buf[attempt] = b""
            if lines or new:  # a new attempt gets its header as soon as it starts
                emit(attempt, lines)
        if stop:
            return
        time.sleep(poll_s)


# --- the status board (ADR-0028) ------------------------------------------------------------------------

STATE_TEXT = {"draft": "작성 중", "specified": "시작 대기", "implementing": "구현 중", "validating": "검사 중",
              "reviewing": "리뷰 중", "responding": "리뷰 처리 중", "needs_decision": "결정 필요",
              "interrupted": "중단됨", "done": "완료", "cancelled": "취소됨"}
JOB_TEXT = {"queued": "대기", "running": "진행 중", "done": "완료", "failed": "실패", "interrupted": "중단"}
BOARD_QUESTIONS, BOARD_LINES = 5, 6  # open questions shown, and lines of each one's text


def _plain(text) -> str:
    """One line of text a model or a person wrote, safe to print: no control characters, no secrets."""
    return redact(_short("".join(c if c.isprintable() else " " for c in str(text))))


def board(root: Path, conn, run_id: str) -> str:
    """The run at a glance. Reads only: unlike `flow status` it does not reconcile, so a dead review worker
    is shown as such and the run's state stays what it is."""
    run = store.get_run(conn, run_id)
    state, last = run["state"], conn.execute("SELECT ts FROM events WHERE run_id=? ORDER BY seq DESC LIMIT 1",
                                             (run_id,)).fetchone()
    at = f" · 마지막 변화 {datetime.fromisoformat(last[0]).astimezone():%m-%d %H:%M:%S}" if last else ""
    out = [f"{run_id} · {STATE_TEXT[state]} ({state}){at}", *([f"주제: {_plain(run['topic'])}"] if run["topic"] else [])]
    if state == "needs_decision" and (why := reviews._park_reason(conn, run_id)):
        out.append(f"멈춘 이유: {questions.REASON_TEXT.get(why, why)}")
    jobs = reviews.round_jobs(conn, run_id, run["plan_version"]) if run["plan_version"] else []
    if jobs:
        max_rounds, _ = reviews._limits(conn, run_id, reviews.plan_of(conn, root, run))
        found = {p["job_id"]: p["findings"] for p in (json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM events WHERE run_id=? AND type='review_job_done'", (run_id,)))}
        out.append(f"리뷰: {jobs[0]['round']}/{max_rounds}회차")
        for j in jobs:
            text = JOB_TEXT[j["state"]]
            if j["state"] == "done":
                text += f", 지적 {found.get(j['job_id'], 0)}건"
            elif j["state"] in ("queued", "running") and j["pid"] is not None and not reviews._alive(j["pid"]):
                text = "작업 프로세스가 없음"
            out.append(f"  {j['review_slot_id']} {j['phase']} · {j['reviewer']} · {j['scope_id']}: {text}")
    rows = conn.execute("SELECT * FROM questions WHERE run_id=? AND state IN ('open','held') ORDER BY n",
                        (run_id,)).fetchall()
    out.append(f"미응답 질문: {len(rows) or '없음'}")
    for q in rows[:BOARD_QUESTIONS]:
        lines = [x for x in map(_plain, q["text"].splitlines()) if x]
        who = "" if q["route"] in questions.PERSON else f", {q['route']}"
        out.append(f"  {q['question_id']}{' (보류)' if q['state'] == 'held' else ''} · {q['task_id']}{who}")
        out += [f"    {x}" for x in lines[:BOARD_LINES]] + (["    …"] if len(lines) > BOARD_LINES else [])
        out += [f"    [{o['id']}] {_plain(o['label'])}" for o in json.loads(q["options"])]
    if len(rows) > BOARD_QUESTIONS:
        out.append(f"  … 외 {len(rows) - BOARD_QUESTIONS}개: {reviews.FLOW} questions {run_id}")
    if waiting := questions.blocked_tasks(conn, run_id):
        out.append("답을 기다리는 작업: " + ", ".join(f"{t} ({'/'.join(q)})" for t, q in sorted(waiting.items())))
    if state in ("needs_decision", "interrupted"):
        out.append(f"다음 명령: {reviews.next_command(conn, run_id)}")
    elif state not in TERMINAL and state != "draft":  # a person starts it; the board never does
        out.append(f"실행이 멈춰 있으면: {reviews.FLOW} drive {run_id}")
    return "\n".join(out)


def follow_board(root: Path, conn, run_id: str, once: bool = False, poll_s: float = 1.0) -> None:
    """Print the board, and again whenever it changed, until the run ends. Clears the screen on a terminal."""
    shown = None
    while True:
        stop = once or store.get_run(conn, run_id)["state"] in TERMINAL  # before the board: the end is shown
        text = board(root, conn, run_id)
        if text != shown:
            print(("\x1b[2J\x1b[H" if sys.stdout.isatty() else "" if shown is None else "\n") + text, flush=True)
            shown = text
        if stop:
            return
        time.sleep(poll_s)
