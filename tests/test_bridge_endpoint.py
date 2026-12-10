"""Phase F2 of the fact bridge `bridge/1`: holomem's endpoint `holomem bridge endpoint --db <path>` (docs/bridge.md
6.1, 6.2, 8.8), run as the orchestrator runs it: a separate process, the request as bytes on stdin.

Requirements, in the user's words:
- a malformed request — not UTF-8, a BOM, cut off, a key twice, NaN, a lone surrogate, an unknown key at any level,
  an unknown operation — is refused with its code and nothing else: nothing written, no part of it echoed on
  stdout or stderr (T-WIRE-01..03); the well-formed request they are all made from is accepted;
- a missing store or one written by a newer release is refused before anything is created or changed in it
  (T-WIRE-04);
- a request about another store is refused as a whole (`wrong_store`, exit 2), also a `lookup` that names none once
  the store has an identity (T-ID-07); a receiving store never sends (`not_a_source`, T-ID-04);
- text that may not leave — excluded, not approved, changed since approval — is on no stream of the endpoint
  (T-EXP-02);
- every exit comes with a complete answer on stdout, and an exception inside says `internal_error` only.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from test_bridge_f1_store import (PAIR_KEY, ROOT, TEXT, TEXT_2, TEXT_3, assert_unchanged, call, file_state, first_run,
                                   revision)
from test_bridge_fixtures import CONTROL, DIRTY, MARKER, _dirty_bytes

pytest.importorskip("numpy")

BASE = "c" * 32  # the store the control request is for
TEXT_4 = "Marker 6b6b: the test camera faces the door."


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "home"
    monkeypatch.setenv("HOLOMEM_HOME", str(folder))
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    return folder


def endpoint(db: Path, raw: bytes) -> tuple[int, bytes, bytes]:
    """The endpoint as a process of its own: (exit status, stdout, stderr), bytes."""
    done = subprocess.run([sys.executable, "-m", "holomem", "bridge", "endpoint", "--db", str(db)], input=raw,
                          capture_output=True, timeout=180, cwd=str(ROOT), env=os.environ.copy())
    return done.returncode, done.stdout, done.stderr


def ask(db: Path, doc: dict) -> tuple[int, dict]:
    """The endpoint in this process (same code path as main, without the streams)."""
    from holomem.bridge.endpoint import answer

    return answer(json.dumps(doc, ensure_ascii=False).encode("utf-8"), db)


def request(op: str, **fields) -> dict:
    return {"protocol": "bridge/1", "op": op, "pair": "p1", **fields}


def made_store(tmp_path: Path, *, identify: bool = True) -> Path:
    from holomem.engine.store import MemoryStore

    db = tmp_path / "store" / "memory_store.db"
    with MemoryStore(db) as store:
        store.add_fact(TEXT)
        if identify:
            from holomem.bridge_store import identify as first_contact

            first_contact(store, "p1")
    MemoryStore.release_all_under(db.parent)
    return db


def control_store(tmp_path: Path, *, receiver: bool = True) -> Path:
    """A store the control request is right for: base_id ccc…, pair p1 at generation 1, epoch 7 (mid-life), the
    pair's receiving store (an `add` goes nowhere else, 8.8) unless *receiver* is False (a source)."""
    db = made_store(tmp_path)
    con = sqlite3.connect(db)
    with con:
        con.execute("UPDATE meta SET value = ? WHERE key = 'bridge_store_id'", (BASE,))
        con.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", [("bridge_epoch:p1", "7"),
                                                                      ("bridge_generation:p1", "1")]
                           + ([("bridge_role:p1", "receiver")] if receiver else []))
    con.close()
    return db


def error(code: str) -> bytes:
    return json.dumps({"protocol": "bridge/1", "error": {"code": code}}).encode("utf-8")


# -- 6.1: the request --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(DIRTY))
def test_t_wire_01_03_every_malformed_request_gets_its_code_and_nothing_else(tmp_path, home, name):
    db = control_store(tmp_path)
    before = file_state(db.parent)
    status, out, err = endpoint(db, _dirty_bytes(name))
    code = DIRTY[name][0]
    assert (status, out, err.replace(b"\r\n", b"\n")) == (2, error(code), f"bridge: {code}\n".encode("ascii"))
    for blob in (out, err):
        assert MARKER.encode("utf-8") not in blob and b"Marker" not in blob
    assert_unchanged(db.parent, before)


def test_t_wire_01_the_control_request_is_accepted(tmp_path, home):
    db = control_store(tmp_path)
    status, out, err = endpoint(db, CONTROL)
    assert status == 0 and err == b""
    answer = json.loads(out.decode("utf-8"))
    assert (answer["protocol"], answer["side"], answer["base_id"], answer["epoch"]) == ("bridge/1", "holomem", BASE, 7)
    # each operation answered by the store: the add written, the change refused by its guard (this store has no
    # fact 7 at version 9) — a result of the operation, not a refusal of the request
    assert [r["op_id"] for r in answer["results"]] == [o["op_id"] for o in json.loads(CONTROL)["ops"]]
    assert [r["result"] for r in answer["results"]] == ["added", "changed_since"]


@pytest.mark.parametrize("change, code", [
    # an unknown key where the fixtures do not put one: identity, a lookup item, a linked entry, a compare
    (lambda d: d["ops"][0].__setitem__("identity", {"version_id": 1, "digest": "0" * 64, "x": 1}), "unknown_field"),
    (lambda d: d["ops"][0]["revision"].update(note=1), "unknown_field"),
    (lambda d: d["ops"][0].update(kind="promote_bind"), "unknown_field"),  # `revision` is no field of a bind
    (lambda d: (d["ops"][0].update(kind="promote_add"), d["ops"][0].pop("revision")), "bad_request"),
    (lambda d: d["ops"][0].update(kind="promote_move"), "unknown_op"),
    (lambda d: d.update(op="rewrite"), "unknown_op"),
    (lambda d: d.update(op="rewrite", note=1), "unknown_field"),  # no op knows that key
    (lambda d: d.pop("epoch"), "bad_request"),
    (lambda d: d.update(epoch="7"), "bad_request"),
    (lambda d: d.update(epoch=True), "bad_request"),
    (lambda d: d.update(epoch=7.0), "bad_request"),
    (lambda d: d.update(ops=[]), "bad_request"),
    (lambda d: d["ops"][0]["revision"].update(valid_from="2026-02-30"), "bad_request"),
    (lambda d: d["ops"][0]["revision"].update(content=" " + d["ops"][0]["revision"]["content"]), "bad_request"),
    (lambda d: d["ops"][0]["revision"].update(keywords=["a, b"]), "bad_request"),
    (lambda d: d["ops"][0]["revision"].update(status="ended", valid_from="2026-03-01", valid_to="2026-01-01"),
     "bad_request"),
    (lambda d: d["ops"][0]["revision"].update(status="ended"), "bad_request"),  # an end needs its date (8.8)
    (lambda d: d["ops"][0].update(src="cccc:12@12"), "bad_request"),
    (lambda d: d["ops"][1]["expect"].update(status="ended"), "bad_request"),  # a change expects a current target
    (lambda d: d["ops"][1]["revision"].update(status="ended"), "bad_request"),  # an ended revision needs its end
    (lambda d: d.update(protocol=None), "protocol_mismatch"),
], ids=lambda v: v if isinstance(v, str) else "")
def test_t_wire_02_derived_defects_get_the_code_of_their_step(tmp_path, home, change, code):
    from holomem.bridge.endpoint import answer

    db = control_store(tmp_path)
    before = file_state(db.parent)
    doc = json.loads(CONTROL)
    change(doc)
    status, got = answer(json.dumps(doc).encode("utf-8"), db)
    assert (status, got) == (2, json.loads(error(code)))
    assert_unchanged(db.parent, before)


@pytest.mark.parametrize("doc, code", [
    (request("lookup", store=BASE, items=[{"target": 1, "x": 1}]), "unknown_field"),
    (request("lookup", store=BASE, items=[{"target": 1, "compare": {**revision(TEXT), "x": 1}}]), "unknown_field"),
    (request("lookup", store=BASE, items=[{"target": 1, "op_id": "op1:" + "0" * 64}]), "bad_request"),
    (request("lookup", store=BASE, items=[]), "bad_request"),
    (request("export", store=BASE, generation=1, linked=[{"fact_id": 1, "agreed_version": 1, "x": 1,
                                                          "agreed_fingerprint": "f1:" + "0" * 64,
                                                          "agreed_core_fingerprint": "c1:" + "0" * 64}]),
     "unknown_field"),
    (request("export", store=BASE, generation=1, purpose="promote"), "bad_request"),  # `linked` required
    (request("export", store=BASE, generation=1, linked=[], purpose="promote"), "bad_request"),  # not an inbox
    (request("export", store=BASE, generation=1), "bad_request"),  # `linked` is required, may be empty (8.8)
    (request("export", store=BASE, generation=1, linked=[], purpose="send"), "bad_request"),
    (request("identify", create="yes"), "bad_request"),
    (request("identify", store=BASE), "unknown_field"),
    ({**request("identify"), "pair": "p1/../x"}, "bad_request"),
], ids=lambda v: v if isinstance(v, str) else "")
def test_t_wire_02_every_request_checks_its_own_fields(tmp_path, home, doc, code):
    db = control_store(tmp_path, receiver=False)  # a source: `export` is its request
    before = file_state(db.parent)
    assert ask(db, doc) == (2, json.loads(error(code)))
    assert_unchanged(db.parent, before)


def test_a_request_over_8_mib_is_refused(tmp_path, home):
    from holomem.bridge.endpoint import MAX_BYTES, answer

    db = control_store(tmp_path)
    doc = json.loads(CONTROL)
    doc["ops"][0]["revision"]["tags"] = "x" * MAX_BYTES
    assert answer(json.dumps(doc).encode("utf-8"), db) == (2, json.loads(error("bad_request")))


# -- 6.2: the store, before it is opened ----------------------------------------------------------------------------------

def test_t_wire_04_a_missing_store_is_no_store_and_is_not_created(tmp_path, home):
    db = tmp_path / "nowhere" / "memory_store.db"
    for doc in (request("identify"), request("lookup", store=None, items=[{"target": 1}]),
                request("export", store=None, generation=1, linked=[]), json.loads(CONTROL)):
        assert ask(db, doc) == (3, json.loads(error("no_store"))), doc["op"]
    assert not db.parent.exists()
    status, out, err = endpoint(db, json.dumps(request("identify")).encode("utf-8"))
    assert (status, out, err.replace(b"\r\n", b"\n")) == (3, error("no_store"), b"bridge: no_store\n")
    assert not db.parent.exists()


def test_t_wire_04_a_store_of_a_newer_release_is_not_touched(tmp_path, home):
    db = control_store(tmp_path)
    con = sqlite3.connect(db)
    with con:
        con.execute("UPDATE meta SET value = '99' WHERE key = 'history_schema'")
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    before = file_state(db.parent)
    for doc in (request("identify"), request("identify", create=True),
                request("lookup", store=BASE, items=[{"target": 1}]), request("export", store=BASE, generation=1, linked=[]),
                json.loads(CONTROL)):
        assert ask(db, doc) == (3, json.loads(error("store_too_new"))), doc["op"]
    assert_unchanged(db.parent, before)


def test_t_id_04_a_receiving_store_is_made_by_identify_and_never_sends(tmp_path, home):
    from holomem.bridge_store import fingerprint, record_approval
    from holomem.engine.store import MemoryStore

    inbox = home / "bridge" / "p1" / "inbox.db"  # the side's own path for the pair's receiving store (8.8)
    status, made = ask(inbox, request("identify", create=True))
    assert status == 0 and made["epoch"] == 0 and made["base_id"] and inbox.exists()
    assert ask(inbox, request("identify", create=True))[1] == made  # a repeat: the same
    assert ask(inbox, request("export", store=made["base_id"], generation=1, linked=[])) == (2, json.loads(error("not_a_source")))
    # a source: its export answers; asked to become the pair's receiver, it refuses and writes nothing
    source = made_store(tmp_path)
    with MemoryStore(source) as store:
        record_approval(store, "p1", 1, fingerprint(bytes(16), revision(TEXT), []), "send")
    MemoryStore.release_all_under(source.parent)
    base = ask(source, request("identify"))[1]["base_id"]
    assert ask(source, request("export", store=base, generation=1, linked=[]))[0] == 0
    assert ask(source, request("identify", create=True)) == (2, json.loads(error("bad_request")))
    with MemoryStore(source) as store:
        assert not store.read("SELECT 1 FROM meta WHERE key = 'bridge_role:p1'")
    MemoryStore.release_all_under(source.parent)
    assert ask(source, request("export", store=base, generation=1, linked=[]))[0] == 0


def test_t_id_07_a_lookup_names_its_store(tmp_path, home):
    db = made_store(tmp_path)
    base = ask(db, request("identify"))[1]["base_id"]
    before = file_state(db.parent)
    for store in ("d" * 32, None):
        assert ask(db, request("lookup", store=store, items=[{"target": 1}])) == (2, json.loads(error("wrong_store")))
    status, out, err = endpoint(db, json.dumps(request("lookup", store=None, items=[{"target": 1}])).encode())
    assert (status, out, err.replace(b"\r\n", b"\n")) == (2, error("wrong_store"), b"bridge: wrong_store\n")
    assert_unchanged(db.parent, before)
    status, found = ask(db, request("lookup", store=base, items=[{"target": 1}]))
    assert status == 0 and found["items"][0]["state"]["status"] == "current"


def test_an_apply_for_another_store_is_refused_before_it_is_opened(tmp_path, home):
    db = control_store(tmp_path)
    doc = json.loads(CONTROL)
    doc["dst_base"] = "d" * 32
    before = file_state(db.parent)
    assert ask(db, doc) == (2, json.loads(error("wrong_store")))
    assert_unchanged(db.parent, before)


def test_a_store_never_identified_reads_as_none(tmp_path, home):
    """Read paths open the file read-only (2.7): a store an older release left (an older schema mark, which any
    writer's open would migrate) is byte for byte the same after `lookup` and `export`."""
    db = made_store(tmp_path, identify=False)
    con = sqlite3.connect(db)
    with con:
        con.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    before = file_state(db.parent)
    status, found = ask(db, request("lookup", store=None, items=[{"target": 1}]))
    assert status == 0 and found["base_id"] is None and found["items"][0]["state"]["status"] == "current"
    status, exported = ask(db, request("export", store=None, generation=1, linked=[], candidates=True))
    assert (status, exported["facts"], exported["base_id"]) == (0, [], None)
    assert_unchanged(db.parent, before)


# -- export over the wire (T-EXP-02) --------------------------------------------------------------------------------

def test_t_exp_02_texts_that_may_not_leave_are_on_no_stream(tmp_path, home):
    from holomem.bridge_store import add_rule, identify, record_approval, state
    from holomem.engine.store import MemoryStore

    db = tmp_path / "store" / "memory_store.db"
    with MemoryStore(db) as store:
        base = identify(store, "p1")["base_id"]
        sent = store.add_fact(TEXT)
        excluded = store.add_fact(TEXT_2, category="project")
        edited = store.add_fact(TEXT_3)
        moved_on = store.add_fact(TEXT_4)
        for fact in (sent, excluded, edited, moved_on):
            record_approval(store, "p1", fact, state(store, fact)["fingerprint"], "send")
        agreed = {"fact_id": moved_on, "agreed_version": state(store, moved_on)["version_id"],
                  "agreed_fingerprint": state(store, moved_on)["fingerprint"], "agreed_core_fingerprint": "c1:" + "0" * 64}
        add_rule(store, "p1", "holomem->hermes", "exclude_category", "project")
        edited_text, moved_text = "Marker 7a7a: the test scanner was moved.", "Marker 8b8b: the test camera is off."
        store.change_fact(edited, edited_text)
        store.change_fact(moved_on, moved_text)
    MemoryStore.release_all_under(db.parent)
    raw = json.dumps(request("export", store=base, generation=1, linked=[agreed], candidates=True)).encode("utf-8")
    status, out, err = endpoint(db, raw)
    assert status == 0 and err == b""
    facts = {f["fact_id"]: f["status"] for f in json.loads(out.decode("utf-8"))["facts"]}
    assert facts == {sent: "current", excluded: "excluded", edited: "changed_since_approval",
                     moved_on: "newer_unapproved"}
    assert TEXT.encode("utf-8") in out, "the approved text is sent"
    for text in (TEXT_2, TEXT_3, edited_text, TEXT_4, moved_text):
        for blob in (out, err):
            assert text.encode("utf-8") not in blob, text
    for path in home.rglob("*") if home.exists() else ():  # logs, state: nothing of the texts either
        if path.is_file():
            data = path.read_bytes()
            assert not any(t.encode("utf-8") in data for t in (TEXT, TEXT_2, TEXT_3, edited_text)), path.name


# -- apply over the wire --------------------------------------------------------------------------------------------

def test_a_value_the_store_refuses_is_bad_request_for_that_operation_only(tools, rcv):
    """An end dated before the target's start: that operation `bad_request`, no receipt; the others applied."""
    from holomem.bridge_store import fingerprint, identify, op_id, state

    identify(tools.store, "p1", create=True)  # the store written is the pair's receiver (8.8)

    fact = call(tools, "memory_add", content=TEXT_2, origin="said", valid_from="2026-06-01")["fact_id"]
    now = state(tools.store, fact)
    expect = {"fact_id": fact, "version_id": now["version_id"], "fingerprint": now["fingerprint"],
              "status": "current"}
    fp = fingerprint(bytes(16), revision(TEXT_2), [])

    def write(kind, **more):
        expected = None if kind == "add" else f"{rcv.dst_base}:{fact}@{expect['version_id']}|{expect['fingerprint']}"
        return {"op_id": op_id(PAIR_KEY, 1, rcv.epoch, "a" * 32, rcv.dst_base, 12, 12, fp, kind, expected),
                "kind": kind, "src": f"{'a' * 32}:12@12", "src_fingerprint": fp, **more}

    doc = {"protocol": "bridge/1", "op": "apply", "pair": "p1", "generation": 1, "epoch": rcv.epoch,
           "src_side": "hermes", "dst_base": rcv.dst_base,
           "ops": [write("end", target=fact, expect=expect, valid_to="2026-01-01", valid_to_exact=True),
                   write("add", revision=revision(TEXT))]}
    status, got = ask(tools.store.db_path, doc)
    assert status == 0 and [r["result"] for r in got["results"]] == ["bad_request", "added"]
    assert got["results"][0] == {"op_id": doc["ops"][0]["op_id"], "result": "bad_request"}
    assert rcv.receipt(doc["ops"][0]["op_id"]) is None and state(tools.store, fact)["status"] == "current"


def test_an_exception_inside_is_internal_error_and_says_nothing_else(tmp_path, home, monkeypatch):
    from holomem import bridge_store
    from holomem.bridge.endpoint import answer

    db = made_store(tmp_path)
    base = ask(db, request("identify"))[1]["base_id"]

    def broken(*_a, **_k):
        raise RuntimeError(f"boom {TEXT}")

    monkeypatch.setattr(bridge_store, "lookup", broken)
    status, got = answer(json.dumps(request("lookup", store=base, items=[{"target": 1}])).encode(), db)
    assert (status, got) == (3, json.loads(error("internal_error")))


def test_the_endpoint_answers_through_the_transport(tmp_path, home):
    """`holomem bridge endpoint` as the orchestrator's transport starts it (6.2, F6): request in, answer out."""
    from holomem.bridge import transport

    db = made_store(tmp_path, identify=False)
    local = transport.Local(argv=(sys.executable, "-m", "holomem", "bridge", "endpoint", "--db", str(db)))
    got = transport.call(local, request("identify"), timeout=180)
    assert isinstance(got, transport.Answer) and got.exit_code == 0
    assert got.document["side"] == "holomem" and len(got.document["base_id"]) == 32
    again = transport.call(local, request("lookup", store=got.document["base_id"], items=[{"target": 1}]),
                           timeout=180)
    assert again.exit_code == 0 and again.document["items"][0]["state"]["status"] == "current"


# `tools` and `rcv` as in tests/test_bridge_f2.py
@pytest.fixture
def tools(tmp_path, monkeypatch):
    from holomem import config
    from holomem.memory import Context, open_memory
    from holomem.state import State
    from holomem.tools import Tools

    monkeypatch.setenv("HOLOMEM_HOME", str(tmp_path / "holo"))
    cfg = config.load()
    ctx = Context(client="claude-code", session_id="s1")
    memory = open_memory(cfg, ctx)
    yield Tools(memory, ctx, State(cfg.state_path))
    memory.store.close()


@pytest.fixture
def rcv(tools):
    return first_run(tools.store)


def test_the_endpoint_opens_a_store_with_its_own_hrr_dim(tmp_path, home):
    """A store whose vectors have another size than the configured one is written to as it is: opening it with the
    configured hrr_dim would re-encode every vector of it (8.8)."""
    from holomem.engine.store import MemoryStore

    db = control_store(tmp_path)
    with MemoryStore(db, hrr_dim=64) as store:  # the person's store, kept at 64
        assert store.read("SELECT value FROM meta WHERE key = 'hrr_dim'")[0][0] == "64"
    MemoryStore.release_all_under(db.parent)
    status, got = ask(db, json.loads(CONTROL))
    assert status == 0 and got["results"][0]["result"] == "added"
    con = sqlite3.connect(db)
    try:
        assert con.execute("SELECT value FROM meta WHERE key = 'hrr_dim'").fetchone()[0] == "64"
    finally:
        con.close()
