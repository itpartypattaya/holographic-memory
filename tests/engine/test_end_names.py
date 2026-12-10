"""A revert of an end gives the fact back as it was before the end, with the names someone declared on it (as a revert
of a change does through version_names). Until 2026-12-10 the end kept no record of them, and the revert gave the
fact back with only the names its text says: the declared one was gone, and the fact bridge saw a revision nobody
had approved (docs/bridge.md 4.1, T-APR-04)."""
from __future__ import annotations

import pytest

pytest.importorskip("numpy")

from holomem.engine.store import MemoryStore

TEXT = "Marker 5e5e: the test printer is on floor 2."


def _declared(store, fact_id: int) -> set[str]:
    return {r[0] for r in store.read("SELECT e.name FROM fact_entities fe JOIN entities e ON e.entity_id = "
                                     "fe.entity_id WHERE fe.fact_id = ? AND e.entity_type = 'declared'", (fact_id,))}


def test_a_revert_of_an_end_gives_back_the_declared_names(tmp_path):
    with MemoryStore(tmp_path / "memory_store.db", hrr_dim=64) as store:
        fact, _ = store.add_fact_status(TEXT, entities=["Zeta Lab"])
        assert _declared(store, fact) == {"Zeta Lab"}
        store.end_fact(fact)
        assert _declared(store, fact) == set()  # an ended fact keeps no links (4.1)
        store.revert_fact(fact)
        assert _declared(store, fact) == {"Zeta Lab"}
        assert not store.read("SELECT 1 FROM version_names"), "the record is used up by the revert"


def test_a_name_deleted_while_the_fact_was_ended_does_not_come_back(tmp_path):
    with MemoryStore(tmp_path / "memory_store.db", hrr_dim=64) as store:
        fact, _ = store.add_fact_status(TEXT, entities=["Zeta Lab"])
        store.end_fact(fact)
        store.delete_entity("Zeta Lab")
        store.revert_fact(fact)
        assert _declared(store, fact) == set()


def test_a_forget_of_an_ended_fact_leaves_no_names_of_it(tmp_path):
    with MemoryStore(tmp_path / "memory_store.db", hrr_dim=64) as store:
        fact, _ = store.add_fact_status(TEXT, entities=["Zeta Lab"])
        store.end_fact(fact)
        assert store.read("SELECT 1 FROM version_names WHERE name = 'Zeta Lab'")
        store.forget_fact(fact)
        assert not store.read("SELECT 1 FROM version_names")
