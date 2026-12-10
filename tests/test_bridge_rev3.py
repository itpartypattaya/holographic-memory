"""Revision 3 of `bridge/1` on holomem (docs/bridge.md 7.2, 8.7, 8.8; review of the Hermes code): an endpoint writes
only into a store meant for it, and an end travels without text.

Requirements, in the user's words:
- received facts land only in the pair's receiving store: a mistaken or hostile orchestrator cannot write them into
  the person's own store (`not_a_receiver`, the whole request, nothing written), and cannot turn the person's store
  into a receiving one (`bad_request`) (T-ID-08); what a source and the main store legitimately take — the start of a
  run, a forget carried back, a promote into the main store — still goes through;
- a fact that was never approved gives no text, even ended and even to a caller that read its fingerprints through
  `lookup` and `export` (T-APR-12); an end of an approved fact still reaches the copy, as its dates.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from test_bridge_endpoint import BASE, ask, control_store, error, request
from test_bridge_f1_store import PAIR_KEY, ROOT, TEXT, TEXT_2, assert_unchanged, file_state

pytest.importorskip("numpy")


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "home"
    monkeypatch.setenv("HOLOMEM_HOME", str(folder))
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    return folder


def facts_of(db: Path) -> list[str]:
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return [r[0] for r in con.execute("SELECT content FROM facts ORDER BY fact_id")]
    finally:
        con.close()


def apply_doc(ops: list[dict], *, base: str = BASE, epoch: int = 8) -> dict:
    return {"protocol": "bridge/1", "op": "apply", "pair": "p1", "generation": 1, "epoch": epoch, "src_side": "hermes",
            "dst_base": base, "ops": ops}


def begin_run(base: str = BASE, epoch: int = 7) -> dict:
    from holomem.bridge_store import run_op_id

    return {"op_id": run_op_id(PAIR_KEY, 1, base, epoch + 1), "kind": "begin_run", "expect_epoch": epoch,
            "last_op": None}


# -- T-ID-08: an endpoint writes only into a store meant for it ----------------------------------------------------------

def test_t_id_08_an_add_into_a_store_that_is_not_the_receiver_is_refused_whole(tmp_path, home):
    from test_bridge_fixtures import CONTROL

    db = control_store(tmp_path, receiver=False)  # the person's own store, a source of the pair
    before, texts = file_state(db.parent), facts_of(db)
    doc = json.loads(CONTROL)
    doc["ops"] = [begin_run(), *doc["ops"]]  # a run's own start in the same request does not let the rest in
    assert ask(db, doc) == (2, json.loads(error("not_a_receiver")))
    assert_unchanged(db.parent, before)
    assert facts_of(db) == texts == [TEXT], "its own recall sees what it saw"


def test_t_id_08_a_source_still_takes_the_start_of_a_run(tmp_path, home):
    db = control_store(tmp_path, receiver=False)
    status, got = ask(db, apply_doc([begin_run()]))
    assert status == 0 and "error" not in got and got["results"][0]["result"] != "not_a_receiver"


def test_t_id_08_promote_add_goes_only_into_the_configured_main_store(tmp_path, home):
    from test_bridge_fixtures import CONTROL

    db = control_store(tmp_path, receiver=False)  # not holomem's configured store (that is <home>/memory_store.db)
    before = file_state(db.parent)
    doc = json.loads(CONTROL)
    add = doc["ops"][0]
    doc["ops"] = [{**add, "kind": "promote_add"}]
    assert ask(db, doc) == (2, json.loads(error("not_a_receiver")))
    assert_unchanged(db.parent, before)


def test_t_id_08_identify_create_only_at_the_pairs_inbox_path_while_it_holds_no_fact(tmp_path, home):
    from holomem.engine.store import MemoryStore

    shared = home / "memory_store.db"  # the person's store: never made a receiver
    with MemoryStore(shared) as s:
        s.add_fact(TEXT)
    MemoryStore.release_all_under(shared.parent)
    before = file_state(shared.parent)
    assert ask(shared, request("identify", create=True)) == (2, json.loads(error("bad_request")))
    assert_unchanged(shared.parent, before)
    elsewhere = tmp_path / "other" / "inbox.db"  # a new file at another path: not made at all
    assert ask(elsewhere, request("identify", create=True)) == (2, json.loads(error("bad_request")))
    assert not elsewhere.exists()
    inbox = home / "bridge" / "p1" / "inbox.db"  # the inbox path, but somebody put a fact there first
    with MemoryStore(inbox) as s:
        s.add_fact(TEXT_2)
    MemoryStore.release_all_under(inbox.parent)
    before = inbox.read_bytes()
    assert ask(inbox, request("identify", create=True)) == (2, json.loads(error("bad_request")))
    wal = Path(f"{inbox}-wal")  # a reader may leave SQLite's WAL index beside it, never a WAL with content
    assert inbox.read_bytes() == before and (not wal.exists() or wal.stat().st_size == 0)


def test_t_id_08_the_inbox_is_made_when_empty_and_taken_again_once_it_is_the_receiver(tmp_path, home):
    inbox = home / "bridge" / "p1" / "inbox.db"
    status, made = ask(inbox, request("identify", create=True))
    assert status == 0 and made["base_id"]
    from holomem.engine.store import MemoryStore

    with MemoryStore(inbox) as s:  # it holds a received fact now
        s.add_fact(TEXT)
    MemoryStore.release_all_under(inbox.parent)
    assert ask(inbox, request("identify", create=True)) == (0, made)


# -- T-APR-12: an end carries no text -------------------------------------------------------------------------------------

def test_t_apr_12_an_ended_fact_never_approved_gives_no_text_to_a_caller_that_read_its_hashes(tmp_path, home):
    from holomem.bridge_store import identify
    from holomem.engine.store import MemoryStore

    db = tmp_path / "src" / "memory_store.db"
    with MemoryStore(db) as s:
        fact = s.add_fact(TEXT)
        s.end_fact(fact)
        base = identify(s, "p1")["base_id"]
    MemoryStore.release_all_under(db.parent)
    answers = []

    def export(agreed_fp: str, agreed_core: str) -> dict:
        status, got = ask(db, request("export", store=base, generation=1, linked=[
            {"fact_id": fact, "agreed_version": 1, "agreed_fingerprint": agreed_fp,
             "agreed_core_fingerprint": agreed_core}]))
        answers.append(json.dumps(got, ensure_ascii=False))
        assert status == 0
        return got["facts"][0]

    status, looked = ask(db, request("lookup", store=base, items=[{"target": fact}]))
    answers.append(json.dumps(looked, ensure_ascii=False))
    fp = looked["items"][0]["state"]["fingerprint"]  # what lookup gives anyone
    core = export(fp, "c1:" + "0" * 64)["core_fingerprint"]  # and export, for "its" agreed fingerprint
    got = export("f1:" + "0" * 64, core)  # an "end of the agreed revision", by hashes alone
    assert got["status"] == "ended" and "revision" not in got and got["valid_to_exact"] in (True, False)
    for blob in answers:
        assert TEXT not in blob
