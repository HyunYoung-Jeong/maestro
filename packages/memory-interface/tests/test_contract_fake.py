import pytest

from memory_interface import MemoryProvider
from memory_interface.contract import CONTRACT_CHECKS, fixture, run_contract
from memory_interface.fake import FakeMemoryProvider


def make(fx):
    p = FakeMemoryProvider(fx)
    return p, p.stage


@pytest.mark.parametrize("check", CONTRACT_CHECKS, ids=lambda c: c.__name__)
def test_contract(check):
    check(make)


def test_run_contract_without_pytest():
    assert run_contract(make) == []


def test_fake_satisfies_protocol_shape():
    p: MemoryProvider = FakeMemoryProvider(fixture())
    for name in ("get_snapshot", "retrieve", "get_related", "ingest", "propose_update", "commit_update"):
        assert callable(getattr(p, name))


def test_contract_catches_a_leaky_provider():
    class Leaky(FakeMemoryProvider):
        @staticmethod
        def _allowed(rec, grant, destination=True):
            return rec["project_id"] == grant.project_id  # ignores scope/kind/destination

    def make_leaky(fx):
        p = Leaky(fx)
        return p, p.stage

    failures = "\n".join(run_contract(make_leaky))
    assert "check_forbidden_never_leaks" in failures
    assert "check_context_level_and_kinds" in failures
