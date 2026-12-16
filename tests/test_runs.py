import pytest

from maestro import MaestroError
from maestro.runs import (ACTIVE, NON_TERMINAL, RESUME, RESUME_TARGETS, STATES, TERMINAL,
                          TRANSITIONS, transition)


def test_every_table_row_is_allowed():
    for from_states, event, to_state in TRANSITIONS:
        for state in from_states:
            if to_state == RESUME:
                for target in RESUME_TARGETS[state]:
                    assert transition(state, event, target) == target
            else:
                assert transition(state, event) == to_state


def reachable(state):
    out = set()
    for from_states, event, to_state in TRANSITIONS:
        if state in from_states:
            out |= set(RESUME_TARGETS[state]) if to_state == RESUME else {to_state}
    return out


@pytest.mark.parametrize("src,dst", [
    ("draft", "done"), ("draft", "implementing"), ("reviewing", "done"),
    ("needs_decision", "done"), ("interrupted", "done"), ("specified", "reviewing"),
    ("done", "draft"), ("cancelled", "draft"), ("draft", "needs_decision"),
])
def test_unlisted_transitions_rejected(src, dst):
    assert dst not in reachable(src)


def test_unknown_event_and_wrong_state_rejected():
    for state, event in [("draft", "completion_verified"), ("reviewing", "completion_verified"),
                         ("needs_decision", "completion_verified"), ("draft", "nope"),
                         ("done", "cancel"), ("cancelled", "cancel"),
                         ("draft", "spec_or_plan_changed")]:
        with pytest.raises(MaestroError):
            transition(state, event)


def test_cancel_from_every_non_terminal_state():
    for state in NON_TERMINAL:
        assert transition(state, "cancel") == "cancelled"
    assert TERMINAL == {"done", "cancelled"}


def test_resume_needs_valid_checkpoint():
    with pytest.raises(MaestroError):
        transition("interrupted", "resume_selected", None)
    with pytest.raises(MaestroError):
        transition("interrupted", "resume_selected", "specified")  # not an executing stage
    assert transition("needs_decision", "decision_resolved", "reviewing") == "reviewing"


def test_decision_pending_is_not_a_run_state():
    assert "decision_pending" not in STATES
    assert all(s in STATES for f, _, t in TRANSITIONS for s in f)
    assert ACTIVE <= set(STATES)


def test_store_records_checkpoint_and_events(tmp_path):
    from maestro import store
    conn = store.connect(tmp_path)
    ts = store.now()
    conn.execute("INSERT INTO runs (run_id, project_id, state, base_sha, context_version,"
                 " created_at, updated_at) VALUES ('r-1','p','implementing','x',1,?,?)", (ts, ts))
    with store.tx(conn):
        s1 = store.apply_transition(conn, "r-1", "external_result_unknown", {})
    assert store.get_run(conn, "r-1")["resume_state"] == "implementing"
    with store.tx(conn):
        s2 = store.apply_transition(conn, "r-1", "resume_selected", {})
    run = store.get_run(conn, "r-1")
    assert (run["state"], run["resume_state"]) == ("implementing", None)
    assert s2 > s1
    with pytest.raises(MaestroError):
        with store.tx(conn):
            store.apply_transition(conn, "r-1", "completion_verified", {})
    assert store.get_run(conn, "r-1")["state"] == "implementing"
    import sqlite3
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM events")
