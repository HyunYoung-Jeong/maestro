"""Run state machine. TRANSITIONS is the single source of allowed run transitions
(orchestration spec §4.4 table, one row per table row). `transition()` consults only it.

`decision_pending` is deliberately absent: it belongs to project decision records, not runs.
"""

from __future__ import annotations

from . import MaestroError

STATES = ("draft", "specified", "implementing", "validating", "reviewing",
          "responding", "needs_decision", "interrupted", "done", "cancelled")
TERMINAL = frozenset({"done", "cancelled"})
NON_TERMINAL = frozenset(STATES) - TERMINAL
ACTIVE = frozenset({"specified", "implementing", "validating", "reviewing", "responding"})
EXECUTING = frozenset({"implementing", "validating", "reviewing", "responding"})

# to_state RESUME = return to the checkpoint stage stored when the run left it.
RESUME = "<checkpoint>"

# (from_states, event, to_state)
TRANSITIONS: tuple[tuple[frozenset[str], str, str], ...] = (
    (frozenset({"draft"}), "spec_confirmed", "specified"),
    (frozenset({"specified"}), "lead_packet_received", "implementing"),
    (frozenset({"implementing"}), "candidates_submitted", "validating"),
    (frozenset({"validating"}), "validation_passed", "reviewing"),
    (frozenset({"validating"}), "validation_failed", "implementing"),
    (frozenset({"reviewing"}), "reviews_stored", "responding"),
    (frozenset({"responding"}), "rework_required", "implementing"),
    (frozenset({"responding"}), "completion_verified", "done"),
    (ACTIVE, "decision_required", "needs_decision"),
    (frozenset({"needs_decision"}), "decision_resolved", RESUME),
    (EXECUTING, "external_result_unknown", "interrupted"),
    (frozenset({"interrupted"}), "resume_selected", RESUME),
    (NON_TERMINAL, "cancel", "cancelled"),
    (ACTIVE, "spec_or_plan_changed", "specified"),
)

# Stages a RESUME may return to, per from-state.
# needs_decision: the checkpoint stage; a spec change resumes from `specified` of the new version.
RESUME_TARGETS = {"needs_decision": ACTIVE, "interrupted": EXECUTING}


def transition(state: str, event: str, resume_state: str | None = None) -> str:
    """Return the next state, or raise if (state, event) is not in TRANSITIONS."""
    for from_states, ev, to_state in TRANSITIONS:
        if ev == event and state in from_states:
            if to_state != RESUME:
                return to_state
            if resume_state not in RESUME_TARGETS[state]:
                raise MaestroError(f"no valid checkpoint stage to resume from {state!r}",
                                   code="invalid_transition", state=state, event=event)
            return resume_state
    raise MaestroError(f"transition not allowed: {state!r} --{event}-->",
                       code="invalid_transition", state=state, event=event)
