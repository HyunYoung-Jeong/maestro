"""`maestro tail RUN --adapter NAME`: follow one provider's model calls in a run as they happen.

Every call writes its CLI's stdout to `.maestro/runs/<run>/**/attempts/<attempt>/stdout` with an
`adapter` file beside it. This follows the newest attempt of one adapter, switches when a newer one
starts, and prints one short line per event. Read-only: it never changes run state or starts a call.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from .questions import redact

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
    """One stdout line -> display lines (secrets redacted). Non-JSON lines are shown as they are."""
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return [redact(_short(line))] if line.strip() else []
    fmt = FORMATTERS.get(adapter)
    lines = fmt(ev) if fmt and isinstance(ev, dict) else [_short(line)]
    return [redact(x) for x in lines]


def attempts(run_dir: Path, adapter: str) -> list[Path]:
    """This adapter's attempt dirs in the run, oldest first."""
    found = [a.parent for a in run_dir.glob("**/attempts/*/adapter")
             if a.read_text("utf-8").strip() == adapter]
    return sorted(found, key=lambda d: (d / "prompt.txt").stat().st_mtime)


def label(run_dir: Path, attempt: Path) -> str:
    """e.g. `lead T-1` or `review T-1 R-1 initial` from the attempt's place in the run dir."""
    parts = attempt.relative_to(run_dir).parts[:-2]  # drop attempts/<id>
    if parts and parts[0] == "reviews":  # reviews/<scope>/<reviewer>/<slot>/<phase>/<job>
        return " ".join(["review", parts[1], *parts[3:5]])
    return " ".join(parts)


def follow(run_dir: Path, adapter: str, finished, out=print, poll_s: float = 0.5, once: bool = False) -> None:
    """Print every event of this adapter's attempts in order; keep following until `finished()` and
    everything written is shown. `once`: show what exists now and return."""
    done: set[Path] = set()
    current, pos, buf = None, 0, b""
    while True:
        stop = once or finished()  # read before the files, so nothing written before the end is lost
        for attempt in attempts(run_dir, adapter):
            if attempt in done:
                continue
            if attempt != current:
                current, pos, buf = attempt, 0, b""
                out(f"── {adapter} · {label(run_dir, attempt)} · {attempt.name} ──")
            stdout = attempt / "stdout"
            if stdout.exists():
                with open(stdout, "rb") as f:
                    f.seek(pos)
                    chunk = f.read()
                pos += len(chunk)
                *complete, buf = (buf + chunk).split(b"\n")
                for raw in complete:
                    for text in render(adapter, raw.decode("utf-8", errors="replace")):
                        out("  " + text)
            newer = attempts(run_dir, adapter)
            if newer[-1] != attempt or stop:  # a later attempt exists: this one is finished
                if buf.strip():
                    for text in render(adapter, buf.decode("utf-8", errors="replace")):
                        out("  " + text)
                done.add(attempt)
                current, pos, buf = None, 0, b""
            else:
                break  # still running: wait for more output
        if stop:
            return
        time.sleep(poll_s)
