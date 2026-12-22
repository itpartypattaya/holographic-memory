"""Phase F2 of the fact bridge `bridge/1` (docs/bridge.md, revision 3): the store's side of `export`, the receiving
role, the operations `change`, `correct`, `end`, `resume`, `revert`, `forget`, and facts an older release left
unsettled. The wire (the endpoint's parsing, exit codes, streams) is in tests/test_bridge_endpoint.py.

Requirements, in the user's words:
- a fact leaves the store only as the revision the owner approved: a fact edited after approval, a fact a rule of the
  pair excludes (even one added after the approval), a fact that moved on past what was sent — none of their text is
  in the answer (T-APR-03, T-APR-08, T-EXP-02); an end of what was sent, and a revert back to an approved revision,
  travel without a new approval, also for a fact with a declared name (T-APR-04);
- what the store answers is read at one moment: an edit made while `export` runs never mixes into it (T-EXP-01);
- a fingerprint changes whenever anything sent changes, also in place (category, keywords, names), and it is
  meaningful only within its own store (T-REV-01, T-REV-02); fields are carried exactly as stored (T-REV-04);
- a change from the other side is written only onto the state the two sides agreed; anything else here since —
  even a category changed in place, or an end that kept the version id — refuses it with nothing written
  (T-APL-01, T-APL-02); a text this store forgot, closed, or is told to restore from another fact never comes back
  through the bridge (T-APL-03..05); `link` adds nothing (T-APL-06); the screen still guards (T-APL-07);
- a fact an older release changed without its history is reported as unsettled, never with a guessed fingerprint,
  until a write settles it (T-APL-09);
- a forget reaches the copy even after a local edit there (T-FGT-10), takes a keep's merged copies with it and says
  which (T-FGT-03), refuses a merged copy, and stops for a question when an independent fact was merged in since
  (T-FGT-08);
- the bridge never reads what ordinary tools or importers printed (T-PRIV-06).
"""
from __future__ import annotations

import ast
import json
import subprocess
import sys

import pytest

from test_bridge_f1_store import (PAIR_KEY, ROOT, SCREENED, SRC_A, TEXT, TEXT_2, TEXT_3, _older_writer_changes, add_op,
                                   assert_no_text, call, expect_of, first_run, link_op, revision, rows, sql_writes)

pytest.importorskip("numpy")


@pytest.fixture
def tools(tmp_path, monkeypatch):
    """holomem's tools over a store of its own (as tests/test_bridge_f1_store.py)."""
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
    """The receiver of the pair's first run in that store."""
    return first_run(tools.store)

MERGE_COPY = "Marker 7f3a: the test router is in room B."  # says what TEXT says: a merge takes it
LOCAL = "Marker 3c3c: the test router moved to room F."


# -- helpers ------------------------------------------------------------------------------------------------------------

def op(rcv, kind: str, target: int, *, expect: dict | None = None, rev: dict | None = None, fact: int = 12,
       version: int = 12, **more) -> dict:
    """A write operation of 8.3 with its op_id (8.5); *rev* and *more* as the kind needs them."""
    from holomem.bridge_store import fingerprint, op_id

    fp = fingerprint(bytes(16), rev or revision(TEXT), [])  # the source's: carried, never compared here
    if kind == "forget":
        expected = f"{rcv.dst_base}:{target}@{more['identity']['version_id']}|{more['identity']['digest']}"
    else:
        expected = f"{rcv.dst_base}:{target}@{expect['version_id']}|{expect['fingerprint']}"
    found = {"op_id": op_id(PAIR_KEY, rcv.generation, rcv.epoch, SRC_A, rcv.dst_base, fact, version, fp, kind,
                            expected),
             "kind": kind, "src": f"{SRC_A}:{fact}@{version}", "src_fingerprint": fp, "target": target, **more}
    if expect is not None:
        found["expect"] = expect
    if rev is not None:
        found["revision"] = rev
    return found


def identity_of(store, fact_id: int, version_id: int | None = None) -> dict:
    """The identity a forget names (12.2): a version of the fact and the digest of its text in this store."""
    from holomem.bridge_store import _digest

    version_id = version_id or rows(store, "SELECT version_id FROM fact_versions WHERE fact_id = ? ORDER BY seq "
                                           "LIMIT 1", (fact_id,))[0]["version_id"]
    content = rows(store, "SELECT content FROM fact_versions WHERE version_id = ?", (version_id,))[0]["content"]
    return {"version_id": version_id, "digest": _digest(store, content)}


def snapshot(store) -> dict:
    """Everything a refusal must leave as it was: rows of facts, versions, names, confirmations."""
    return {t: rows(store, f"SELECT * FROM {t} ORDER BY 1") for t in
            ("facts", "fact_versions", "fact_entities", "fact_confirmations", "forgotten")}


def linked_entry(store, fact_id: int) -> dict:
    """The agreed state as the orchestrator keeps it after a sync (9.2): version, fingerprint, core fingerprint."""
    from holomem.bridge_store import _key, core_fingerprint, revision_of, state

    now = state(store, fact_id)
    rev, _ = revision_of(store, fact_id)
    return {"fact_id": fact_id, "agreed_version": now["version_id"], "agreed_fingerprint": now["fingerprint"],
            "agreed_core_fingerprint": core_fingerprint(_key(store), rev)}


def export_of(store, *, linked=(), candidates=False) -> dict:
    from holomem.bridge_store import export

    return {f["fact_id"]: f for f in export(store, "p1", linked=list(linked), candidates=candidates)["facts"]}


def approve(store, fact_id: int, decision: str = "send") -> str:
    from holomem.bridge_store import record_approval, state

    fp = state(store, fact_id)["fingerprint"]
    record_approval(store, "p1", fact_id, fp, decision)
    return fp


def assert_absent(blob: bytes, *texts: str) -> None:
    """No fact text in *blob*, as UTF-8 or in the console's code page (14)."""
    for text in texts:
        for encoding in ("utf-8", "cp866", "cp1251"):
            try:
                needle = text.encode(encoding)
            except UnicodeEncodeError:
                continue
            assert needle not in blob, text


# -- fingerprints: what a revision is (4.1, 4.2) --------------------------------------------------------------------

def test_t_rev_01_a_change_in_place_gives_a_new_fingerprint_at_the_same_version(tools, rcv):
    from holomem.bridge_store import state

    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    seen = [state(tools.store, fact)]
    call(tools, "memory_update", fact_id=fact, category="project")
    seen.append(state(tools.store, fact))
    call(tools, "memory_update", fact_id=fact, keywords=["router"])
    seen.append(state(tools.store, fact))
    call(tools, "memory_correct", fact_id=fact, content=TEXT, entities=["Zeta Lab"])  # the same text: a name only
    seen.append(state(tools.store, fact))
    assert len({s["version_id"] for s in seen}) == 1, "none of these is a new version"
    assert len({s["fingerprint"] for s in seen}) == 4, "each of them is a new revision"


def test_t_rev_02_the_same_revision_in_two_stores_has_two_fingerprints(tmp_path):
    from holomem.bridge_store import _digest, _key, core_fingerprint, revision_of, state
    from holomem.engine.store import MemoryStore

    found = []
    for name in ("one", "two"):
        with MemoryStore(tmp_path / name / "memory_store.db") as store:
            fact = store.add_fact(TEXT)
            rev, _ = revision_of(store, fact)
            found.append((rev, state(store, fact)["fingerprint"], core_fingerprint(_key(store), rev),
                          _digest(store, TEXT)))
    (rev_1, fp_1, core_1, digest_1), (rev_2, fp_2, core_2, digest_2) = found
    assert rev_1 == rev_2, "the same revision"
    assert fp_1 != fp_2 and core_1 != core_2 and digest_1 != digest_2, "keyed per store: not comparable across"


def test_t_rev_04_fields_are_carried_as_stored_and_only_the_fingerprint_sorts(tools, rcv):
    """A store may hold keywords equal but for case and tags with edge spaces (another release, the other plugin):
    the revision on the wire keeps them, in their order; the fingerprint sorts them (4.2); `add` writes them back
    byte for byte."""
    from holomem.bridge_store import _key, export, fingerprint, revision_of, state

    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    stored = "  lab bench  \nkeywords: room, Room, Shelf"
    with tools.store._tx():
        tools.store._write("UPDATE facts SET tags = ? WHERE fact_id = ?", (stored, fact))
        tools.store._write("UPDATE fact_versions SET tags = ? WHERE fact_id = ?", (stored, fact))
    approve(tools.store, fact)
    sent = export(tools.store, "p1", candidates=True)["facts"][0]
    rev = sent["revision"]
    assert rev["tags"] == "  lab bench  " and rev["keywords"] == ["room", "Room", "Shelf"]
    key = _key(tools.store)
    assert sent["fingerprint"] == fingerprint(key, {**rev, "keywords": ["Shelf", "Room", "room"]}, [])
    assert sent["fingerprint"] != fingerprint(key, {**rev, "keywords": ["room", "Shelf"]}, [])
    # received: written as given, read back the same
    answer = rcv.apply(add_op(rcv, TEXT_2, tags="  lab bench  ", keywords=["room", "Room", "Shelf"]))
    assert answer["result"] == "added"
    target = answer["target"]["fact_id"]
    assert rows(tools.store, "SELECT tags FROM facts WHERE fact_id = ?", (target,))[0]["tags"] == stored
    back, _ = revision_of(tools.store, target)
    assert (back["tags"], back["keywords"]) == ("  lab bench  ", ["room", "Room", "Shelf"])
    assert state(tools.store, target)["fingerprint"] == fingerprint(key, {**back, "content": TEXT_2}, [])


# -- export: what may leave (5, 7) ------------------------------------------------------------------------------------

def test_t_apr_03_an_approved_fact_edited_before_export_is_not_sent(tools, rcv):
    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    approve(tools.store, fact)
    assert export_of(tools.store, candidates=True)[fact]["revision"]["content"] == TEXT
    call(tools, "memory_change", fact_id=fact, content=TEXT_2)
    got = export_of(tools.store, candidates=True)[fact]
    assert got["status"] == "changed_since_approval" and "revision" not in got
    assert_absent(json.dumps(got, ensure_ascii=False).encode("utf-8"), TEXT, TEXT_2)


def test_t_apr_04_end_and_revert_to_approved_travel_a_new_text_does_not(tools, rcv):
    """A fact with a declared name, approved and sent. Its end travels without a new approval although the ended
    revision drops the name (4.1: the core fingerprint is compared, 5.2); a revert back to the approved revision
    travels because its approval stands; a new text waits for its own approval."""
    named = "Marker 5e5e: the test printer is on floor 2."
    fact = call(tools, "memory_add", content=named, origin="said", entities=["Zeta Lab"])["fact_id"]
    approve(tools.store, fact)
    agreed = linked_entry(tools.store, fact)
    sent = export_of(tools.store, linked=[agreed])[fact]
    assert sent["status"] == "current" and "Zeta Lab" in sent["revision"]["entities"]
    # a new text: not sent
    call(tools, "memory_change", fact_id=fact, content=TEXT_2)
    got = export_of(tools.store, linked=[agreed])[fact]
    assert got["status"] == "newer_unapproved" and "revision" not in got
    assert_absent(json.dumps(got, ensure_ascii=False).encode("utf-8"), TEXT_2, named)
    # reverted to the approved revision, the name with it: sent again, as it was approved
    call(tools, "memory_revert", fact_id=fact)
    got = export_of(tools.store, linked=[agreed])[fact]
    assert got["fingerprint"] == agreed["agreed_fingerprint"] and got["revision"]["content"] == named
    assert got["agreed_now"] == "current" and [h["status"] for h in got["history_since_agreed"]] == ["corrected"]
    # ended: no names in the ended revision, the end travels all the same — as its dates, without text (7.2 rev. 3)
    call(tools, "memory_end", fact_id=fact, valid_to=tools.store.today())
    got = export_of(tools.store, linked=[agreed])[fact]
    assert got["status"] == "ended" and "revision" not in got
    assert (got["valid_to"], got["valid_to_exact"]) == (tools.store.today(), True)
    assert_absent(json.dumps(got, ensure_ascii=False).encode("utf-8"), named)
    assert got["fingerprint"] != agreed["agreed_fingerprint"]
    assert got["core_fingerprint"] == agreed["agreed_core_fingerprint"] and got["agreed_now"] == "ended"


def test_t_apr_04_a_revert_of_an_end_travels_as_the_approved_revision(tools, rcv):
    """The end records the declared names and its revert gives them back (tests/engine/test_end_names.py): the
    reverted revision is the approved one, its approval stands."""
    named = "Marker 5e5e: the test printer is on floor 2."
    fact = call(tools, "memory_add", content=named, origin="said", entities=["Zeta Lab"])["fact_id"]
    approve(tools.store, fact)
    agreed = linked_entry(tools.store, fact)
    call(tools, "memory_end", fact_id=fact)
    call(tools, "memory_revert", fact_id=fact)
    got = export_of(tools.store, linked=[agreed])[fact]
    assert got["fingerprint"] == agreed["agreed_fingerprint"] and got["revision"]["content"] == named


def test_t_apr_08_a_rule_added_after_approval_excludes_the_fact(tools, rcv):
    from holomem.bridge_store import add_rule
    from holomem.engine.entity_names import entity_key as entity_key_of

    by_name = call(tools, "memory_add", content=TEXT, origin="said", entities=["Zeta Lab"])["fact_id"]
    by_category = call(tools, "memory_add", content=TEXT_2, origin="said", category="health")["fact_id"]
    for fact in (by_name, by_category):
        approve(tools.store, fact)
    linked = [linked_entry(tools.store, f) for f in (by_name, by_category)]
    assert all("revision" in f for f in export_of(tools.store, linked=linked).values())
    add_rule(tools.store, "p1", "holomem->hermes", "exclude_entity", entity_key_of("Zeta Lab"))
    add_rule(tools.store, "p1", "holomem->hermes", "exclude_category", "health")
    add_rule(tools.store, "p1", "hermes->holomem", "exclude_category", "general")  # the other way: not this store's
    got = export_of(tools.store, linked=linked, candidates=True)
    assert got[by_name] == {"fact_id": by_name, "status": "excluded"}
    assert got[by_category] == {"fact_id": by_category, "status": "excluded"}
    assert_absent(json.dumps(list(got.values()), ensure_ascii=False).encode("utf-8"), TEXT, TEXT_2)
    assert_no_text(tools.store)  # rules and approvals hold keys and fingerprints only


def test_an_exclude_decision_keeps_the_fact_in(tools, rcv):
    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    approve(tools.store, fact)
    approve(tools.store, fact, "exclude")
    assert export_of(tools.store, candidates=True)[fact] == {"fact_id": fact, "status": "excluded"}


def test_export_reports_forgotten_merged_unknown_and_writes_nothing(tools, rcv):
    from holomem.bridge_store import _digest

    gone = call(tools, "memory_add", content=TEXT_3, origin="said")["fact_id"]
    digest = _digest(tools.store, TEXT_3)
    agreed_gone = linked_entry(tools.store, gone)
    call(tools, "memory_forget", fact_id=gone)
    keep = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    copy = call(tools, "memory_add", content=MERGE_COPY, origin="said")["fact_id"]
    agreed_copy = linked_entry(tools.store, copy)
    call(tools, "memory_merge", fact_id=keep, **{"from": [copy]})
    unknown = {**agreed_copy, "fact_id": 999}
    with sql_writes(tools.store) as writes:
        got = export_of(tools.store, linked=[agreed_gone, agreed_copy, unknown])
    assert writes == []
    assert got[gone] == {"fact_id": gone, "status": "forgotten", "digests": [digest]}
    assert got[copy] == {"fact_id": copy, "status": "merged_into", "into": f"{rcv.dst_base}:{keep}"}
    assert got[999] == {"fact_id": 999, "status": "unknown"}


def test_t_exp_01_an_edit_while_export_runs_does_not_mix_into_it(tools, rcv, monkeypatch, tmp_path):
    """Another process edits the fact and withdraws the approval of the new text in one transaction, while `export`
    stands between reading the approvals and reading the fact. Read at two moments, the new text would leave with
    the approval that the same edit withdrew; read in one snapshot the answer is the old state, whole."""
    from holomem import bridge_store
    from holomem.engine.store import MemoryStore

    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    old_fp = approve(tools.store, fact)
    # A writer can commit while a reader stands in a transaction only in WAL; under a rollback journal it waits for
    # the reader, and there is nothing to mix. A SQLite with the WAL-reset bug (python.org Windows builds: 3.45-3.49)
    # never turns WAL on for a new file, but a file already in WAL stays in it: put the file there, as production does.
    tools.store._conn.execute("PRAGMA journal_mode=WAL")
    assert tools.store.read("PRAGMA journal_mode")[0][0] == "wal", "a reader and a writer at once need WAL"
    # the fingerprint the new text will have here: the same change made on a copy of the file (same key, same names)
    copy = tmp_path / "copy" / "memory_store.db"
    copy.parent.mkdir()
    tools.store._conn.execute("VACUUM INTO ?", (str(copy),))
    with MemoryStore(copy) as other:
        other.change_fact(fact, TEXT_2)
        new_fp = bridge_store.state(other, fact)["fingerprint"]
    MemoryStore.release_all_under(copy.parent)
    bridge_store.record_approval(tools.store, "p1", fact, new_fp, "send")  # approved once, withdrawn by the edit
    script = ("import sys\nsys.path.insert(0, sys.argv[1])\nfrom holomem.engine.store import MemoryStore\n"
              "s = MemoryStore(sys.argv[2])\nwith s._tx():\n"
              "    s.change_fact(int(sys.argv[3]), sys.argv[4])\n"
              "    s._write(\"DELETE FROM bridge_approvals WHERE fingerprint = ?\", (sys.argv[5],))\n"
              "    s._write(\"DELETE FROM bridge_approvals WHERE fingerprint = ?\", (sys.argv[6],))\ns.close()\n")
    real = bridge_store._rules

    def rules_then_edit(store, pair, side):
        found = real(store, pair, side)
        done = subprocess.run([sys.executable, "-c", script, str(ROOT), str(tools.store.db_path), str(fact), TEXT_2,
                               new_fp, old_fp], capture_output=True, timeout=120)
        assert done.returncode == 0, done.stderr.decode("utf-8", "replace")[-800:]
        return found

    monkeypatch.setattr(bridge_store, "_rules", rules_then_edit)
    got = export_of(tools.store, candidates=True)[fact]
    monkeypatch.undo()
    assert got["revision"]["content"] == TEXT and got["fingerprint"] == old_fp, "the old state, whole"
    after = export_of(tools.store, candidates=True)
    assert fact not in after, "after the edit: no approval left, nothing to send"
    assert rows(tools.store, "SELECT content FROM facts WHERE fact_id = ?", (fact,))[0]["content"] == TEXT_2


# -- unsettled facts (8.8) --------------------------------------------------------------------------------------------

def test_t_apl_09_a_fact_an_older_release_changed_is_unsettled_until_a_write(tools, rcv):
    from holomem.bridge_store import lookup, state

    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    approve(tools.store, fact)
    agreed = linked_entry(tools.store, fact)
    _older_writer_changes(tools.store, fact, TEXT_2)
    with sql_writes(tools.store) as writes:
        found = lookup(tools.store, [{"target": fact}, {"target": fact, "compare": revision(TEXT_2)}])
        exported = export_of(tools.store, linked=[agreed])
    assert writes == []
    assert found[0]["state"] == {"fact_id": fact, "status": "unsettled"}
    assert found[1]["compare"] == "different"
    assert exported[fact] == {"fact_id": fact, "status": "unsettled"}
    assert_absent(json.dumps([found, exported], ensure_ascii=False).encode("utf-8"), TEXT, TEXT_2)
    # the next operation applied here settles the history in its own transaction, before its guards
    assert rcv.apply(add_op(rcv, TEXT_3))["result"] == "added"
    now = state(tools.store, fact)
    assert now["status"] == "current" and now["fingerprint"].startswith("f1:")
    assert [r["status"] for r in rows(tools.store, "SELECT status FROM fact_versions WHERE fact_id = ? ORDER BY seq",
                                      (fact,))] == ["changed", "current"]


# -- apply: the guards of 8.3 and 8.6 ---------------------------------------------------------------------------------

def test_t_apl_01_a_category_changed_in_place_here_refuses_the_change(tools, rcv):
    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    agreed = expect_of(tools.store, fact)
    call(tools, "memory_update", fact_id=fact, category="project")  # same version id, new fingerprint
    before = snapshot(tools.store)
    change = op(rcv, "change", fact, expect=agreed, rev=revision(TEXT_2))
    answer = rcv.apply(change)
    assert answer["result"] == "changed_since" and answer["target"]["version_id"] == agreed["version_id"]
    assert snapshot(tools.store) == before
    assert rcv.receipt(change["op_id"])["result"] == "changed_since"


def test_t_apl_02_an_end_here_that_kept_the_version_refuses_the_change(tools, rcv):
    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    agreed = expect_of(tools.store, fact)
    call(tools, "memory_end", fact_id=fact)
    assert expect_of(tools.store, fact)["version_id"] == agreed["version_id"]
    before = snapshot(tools.store)
    for kind in ("change", "correct"):
        answer = rcv.apply(op(rcv, kind, fact, expect=agreed, rev=revision(TEXT_2)))
        assert answer["result"] == "changed_since" and answer["target"]["status"] == "ended"
    assert snapshot(tools.store) == before


def test_t_apl_03_restore_of_another_facts_version_is_a_past_version_here(tools, rcv):
    """`restore_of` passes the past-version check only for that version of the target itself (8.3)."""
    old = "Marker 4d4d: the test fan is quiet."
    target = call(tools, "memory_add", content=old, origin="said")["fact_id"]
    own_old = expect_of(tools.store, target)["version_id"]
    call(tools, "memory_change", fact_id=target, content=TEXT)
    other = call(tools, "memory_add", content=TEXT_3, origin="said")["fact_id"]
    others = expect_of(tools.store, other)["version_id"]
    call(tools, "memory_change", fact_id=other, content="Marker 4e4e: the test fan is loud.")
    agreed = expect_of(tools.store, target)
    before = snapshot(tools.store)
    named_elsewhere = rcv.apply(op(rcv, "change", target, expect=agreed, rev=revision(old), restore_of=others))
    assert named_elsewhere["result"] == "past_version_here"
    elsewhere = rcv.apply(op(rcv, "change", target, expect=agreed, rev=revision(TEXT_3), version=13))
    assert elsewhere["result"] == "past_version_here", "another fact's closed version, restore_of or not"
    assert snapshot(tools.store) == before
    back = rcv.apply(op(rcv, "change", target, expect=agreed, rev=revision(old), restore_of=own_old, version=14))
    assert back["result"] == "changed"
    assert rows(tools.store, "SELECT content FROM facts WHERE fact_id = ?", (target,))[0]["content"] == old


def test_t_apl_04_an_add_of_a_forgotten_text_writes_no_row_and_no_index_entry(tools, rcv):
    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    call(tools, "memory_forget", fact_id=fact)
    add = add_op(rcv, TEXT.upper())  # the tombstone matches the text normalised (4.3)
    with sql_writes(tools.store) as writes:
        answer = rcv.apply(add)
    assert answer == {"op_id": add["op_id"], "result": "forgotten_here"}
    inserted = [w for w in writes if w.lstrip().upper().startswith("INSERT")]
    assert inserted and all(w.lstrip().upper().startswith("INSERT INTO BRIDGE_RECEIPTS") for w in inserted), inserted
    assert rows(tools.store, "SELECT * FROM facts") == []
    assert rows(tools.store, "SELECT rowid FROM facts_fts WHERE facts_fts MATCH 'router'") == []


def test_t_apl_05_an_add_of_a_corrected_text_is_a_past_version_here(tools, rcv):
    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    call(tools, "memory_correct", fact_id=fact, content=TEXT_2)
    before = snapshot(tools.store)
    assert rcv.apply(add_op(rcv, TEXT))["result"] == "past_version_here"
    assert snapshot(tools.store) == before


def test_t_apl_06_link_adds_nothing_and_another_text_is_not_the_same(tools, rcv):
    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    agreed = expect_of(tools.store, fact)
    before = snapshot(tools.store)
    linked = rcv.apply(link_op(rcv, TEXT, fact, agreed, entities=["Zeta Lab"], keywords=["router"]))
    assert linked["result"] == "linked" and linked["target"]["version_id"] == agreed["version_id"]
    assert snapshot(tools.store) == before, "no version, no confirmation, no name"
    other = rcv.apply(link_op(rcv, TEXT + " ", fact, agreed))  # compared literally, no trimming (8.8)
    assert other["result"] == "not_same_text" and snapshot(tools.store) == before


@pytest.mark.parametrize("kind", ["add", "change"])
@pytest.mark.parametrize("where", ["content", "keywords"])
def test_t_apl_07_the_screen_refuses_without_its_reason(tools, rcv, kind, where):
    rev = revision(SCREENED) if where == "content" else revision(TEXT_2, keywords=[SCREENED.rstrip(".")])
    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    before = snapshot(tools.store)
    if kind == "add":
        answer = rcv.apply(add_op(rcv, rev["content"], keywords=rev["keywords"]))
        assert answer == {"op_id": answer["op_id"], "result": "screened"}
    else:
        answer = rcv.apply(op(rcv, "change", fact, expect=expect_of(tools.store, fact), rev=rev))
        assert answer["result"] == "screened" and set(answer) == {"op_id", "result", "target"}
    assert snapshot(tools.store) == before
    assert rcv.receipt(answer["op_id"])["result"] == "screened"
    assert_absent(json.dumps(answer, ensure_ascii=False).encode("utf-8"), SCREENED, SCREENED.rstrip("."))
    assert_no_text(tools.store)


def test_every_kind_writes_through_the_plugins_own_handlers(tools, rcv):
    """change, correct, end, resume, revert: each answered with the target as it is after, a receipt holding the
    same, and the version written as the bridge's (`via=bridge`, the op_id as the session)."""
    from holomem.bridge_store import state

    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    steps = []

    def step(kind: str, n: int, **more) -> dict:
        answer = rcv.apply(op(rcv, kind, fact, expect=expect_of(tools.store, fact), version=n, **more))
        receipt = rcv.receipt(answer["op_id"])
        assert answer["target"] == state(tools.store, fact)
        assert (receipt["result"], receipt["target_fp_after"], receipt["target_status_after"]) == (
            answer["result"], answer["target"].get("fingerprint"), answer["target"]["status"])
        steps.append(answer["result"])
        return answer

    first = expect_of(tools.store, fact)["version_id"]
    changed = step("change", 13, rev=revision(TEXT_2, origin="inferred"))
    v = rows(tools.store, "SELECT * FROM fact_versions WHERE fact_id = ? AND status = 'current'", (fact,))[0]
    assert (v["content"], v["src_via"], v["src_platform"], v["src_origin"], v["src_session_id"]) == (
        TEXT_2, "bridge", "hermes", "inferred", changed["op_id"])
    step("correct", 14, rev=revision(TEXT_3))
    step("revert", 15, restore_of=rows(tools.store, "SELECT supersedes FROM fact_versions WHERE fact_id = ? AND "
                                                    "status = 'current'", (fact,))[0]["supersedes"])
    assert rows(tools.store, "SELECT content FROM facts WHERE fact_id = ?", (fact,))[0]["content"] == TEXT_2
    day = tools.store.today()
    step("end", 16, valid_to=day, valid_to_exact=True)
    assert state(tools.store, fact)["status"] == "ended"
    already = rcv.apply(op(rcv, "end", fact, expect=expect_of(tools.store, fact), version=17, valid_to=day,
                           valid_to_exact=True))
    assert already["result"] == "already"
    step("resume", 18, rev=revision(TEXT))
    assert steps == ["changed", "corrected", "reverted", "ended", "resumed"]
    assert rows(tools.store, "SELECT content FROM facts WHERE fact_id = ?", (fact,))[0]["content"] == TEXT
    assert first in {r["version_id"] for r in rows(tools.store, "SELECT version_id FROM fact_versions")}
    assert rows(tools.store, "SELECT COUNT(*) AS n FROM fact_confirmations")[0]["n"] == 0
    assert_no_text(tools.store)


def test_a_date_the_store_refuses_writes_nothing(tools, rcv):
    """An end before the target's start is the request's fault: the operation is rolled back, with no receipt; the
    endpoint answers it `bad_request` (tests/test_bridge_endpoint.py)."""
    fact = call(tools, "memory_add", content=TEXT, origin="said", valid_from="2026-06-01")["fact_id"]
    end = op(rcv, "end", fact, expect=expect_of(tools.store, fact), valid_to="2026-01-01", valid_to_exact=True)
    before = snapshot(tools.store)
    with pytest.raises(ValueError):
        rcv.apply(end)
    assert snapshot(tools.store) == before and rcv.receipt(end["op_id"]) is None


def test_a_change_of_metadata_alone_is_made_in_place(tools, rcv):
    """The source changed only category or keywords (same text, same version id there): here too, no new version."""
    from holomem.bridge_store import revision_of

    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    agreed = expect_of(tools.store, fact)
    answer = rcv.apply(op(rcv, "change", fact, expect=agreed, rev=revision(TEXT, category="equipment",
                                                                           keywords=["router"])))
    assert answer["result"] == "changed" and answer["target"]["version_id"] == agreed["version_id"]
    rev, _ = revision_of(tools.store, fact)
    assert (rev["category"], rev["keywords"]) == ("equipment", ["router"])


# -- forget (12.2) ----------------------------------------------------------------------------------------------------

def test_t_fgt_10_a_forget_wins_over_a_local_edit(tools, rcv):
    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    identity = identity_of(tools.store, fact)
    call(tools, "memory_change", fact_id=fact, content=LOCAL)  # edited here since the last run
    forget = op(rcv, "forget", fact, identity=identity, expect_group=[])
    answer = rcv.apply(forget)
    assert answer["result"] == "forgotten" and answer["target"] == {"fact_id": fact, "status": "forgotten"}
    assert answer["merged_copies"] == [] and answer["scrub"] in ("done", "pending")
    assert rows(tools.store, "SELECT * FROM fact_versions WHERE fact_id = ?", (fact,)) == []
    receipt = rcv.receipt(forget["op_id"])
    assert receipt["target_status_after"] == "forgotten" and receipt["flags"] == "target_forgotten"
    again = rcv.apply(op(rcv, "forget", fact, identity=identity, expect_group=[], version=13))
    assert again["result"] == "already"


def test_a_forget_of_another_fact_under_the_id_is_not_the_same_fact(tools, rcv):
    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    wrong = {"version_id": identity_of(tools.store, fact)["version_id"], "digest": "0" * 64}
    before = snapshot(tools.store)
    assert rcv.apply(op(rcv, "forget", fact, identity=wrong, expect_group=[]))["result"] == "not_same_fact"
    assert snapshot(tools.store) == before


def test_t_fgt_03_a_keep_takes_its_copies_and_a_copy_is_refused(tools, rcv):
    keep = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    copy = call(tools, "memory_add", content=MERGE_COPY, origin="said")["fact_id"]
    call(tools, "memory_merge", fact_id=keep, **{"from": [copy]})
    before = snapshot(tools.store)
    of_copy = rcv.apply(op(rcv, "forget", copy, identity=identity_of(tools.store, copy), expect_group=[]))
    assert of_copy["result"] == "target_merged"
    assert of_copy["target"] == {"fact_id": copy, "status": "merged", "into": f"{rcv.dst_base}:{keep}"}
    assert snapshot(tools.store) == before
    of_keep = rcv.apply(op(rcv, "forget", keep, identity=identity_of(tools.store, keep), expect_group=[copy],
                           version=13))
    assert of_keep["result"] == "forgotten" and of_keep["merged_copies"] == [copy]
    assert rows(tools.store, "SELECT fact_id FROM fact_versions WHERE fact_id IN (?, ?)", (keep, copy)) == []
    assert {r["fact_id"] for r in rows(tools.store, "SELECT fact_id FROM forgotten")} == {keep, copy}


def test_t_fgt_08_a_fact_merged_in_since_stops_the_forget(tools, rcv):
    target = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    identity = identity_of(tools.store, target)  # agreed at the last sync, with no group
    independent = call(tools, "memory_add", content=MERGE_COPY, origin="said")["fact_id"]
    call(tools, "memory_merge", fact_id=target, **{"from": [independent]})
    before = snapshot(tools.store)
    answer = rcv.apply(op(rcv, "forget", target, identity=identity, expect_group=[]))
    assert answer["result"] == "group_changed" and answer["target"]["group"] == [independent]
    assert snapshot(tools.store) == before, "the merged fact is kept"


# -- the bridge reads no tool output (14) ------------------------------------------------------------------------------

def test_t_priv_06_the_bridge_never_parses_tool_or_importer_output():
    """Ordinary tools and importers print text (a hint may quote a fact): the bridge's modules do not import the
    importers, the exporters, the hooks or the MCP server, and never call a tool to read its answer."""
    modules = [ROOT / "holomem" / "bridge_store.py", *sorted((ROOT / "holomem" / "bridge").glob("*.py"))]
    banned = {f"holomem.{name}" for name in ("importers", "export", "hooks", "mcp_server", "journal", "extract")}
    for path in modules:
        package = ".".join(path.relative_to(ROOT).with_suffix("").parts[:-1])  # holomem or holomem.bridge
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                # the module as imported, relative imports resolved: holomem.bridge.journal (the orchestrator's
                # text-free journal, 9.1) is not holomem.journal (the task-outcome journal, which may quote text)
                base = ".".join(package.split(".")[:len(package.split(".")) - node.level + 1]) if node.level else ""
                module = ".".join(x for x in (base, node.module or "") if x)
                found = {module} | {f"{module}.{a.name}" for a in node.names}
                assert not found & banned, (path.name, node.lineno)
                if module == "holomem.tools":
                    assert {a.name for a in node.names} <= {"_PERSON", "write_problem"}, (path.name, node.lineno)
            elif isinstance(node, ast.Import):
                assert not any(a.name in banned for a in node.names), path.name
            elif isinstance(node, ast.Attribute):  # a tool's call; the transport's own call (F6) carries requests
                transport_call = node.attr == "call" and isinstance(node.value, ast.Name) and node.value.id == "transport"
                assert transport_call or not (node.attr == "call" or node.attr.startswith("memory_")), (path.name,
                                                                                                      node.lineno)


@pytest.mark.parametrize("kind", ["change", "correct"])
def test_a_change_that_ended_at_the_source_is_written_and_ended(tools, rcv, kind):
    """The source changed the fact and then ended it between two runs: only the last state travels, written and
    ended in one operation (8.8)."""
    from holomem.bridge_store import revision_of

    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    day = tools.store.today()
    answer = rcv.apply(op(rcv, kind, fact, expect=expect_of(tools.store, fact),
                          rev=revision(TEXT_2, status="ended", valid_to=day, valid_to_exact=False)))
    assert answer["result"] == {"change": "changed", "correct": "corrected"}[kind]
    assert answer["target"]["status"] == "ended"
    rev, _ = revision_of(tools.store, fact)
    assert (rev["content"], rev["status"], rev["valid_to"], rev["valid_to_exact"]) == (TEXT_2, "ended", day, False)
    assert rows(tools.store, "SELECT * FROM facts") == []


def test_a_resume_that_ended_again_is_written_and_ended(tools, rcv):
    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    call(tools, "memory_end", fact_id=fact, valid_to="2026-01-01")
    day = tools.store.today()
    answer = rcv.apply(op(rcv, "resume", fact, expect=expect_of(tools.store, fact),
                          rev=revision(TEXT_2, valid_from="2026-02-01", status="ended", valid_to=day)))
    assert answer["result"] == "resumed" and answer["target"]["status"] == "ended"
    statuses = [r["status"] for r in rows(tools.store, "SELECT status FROM fact_versions WHERE fact_id = ? ORDER BY "
                                                       "seq", (fact,))]
    assert statuses == ["ended", "ended"]


def test_a_forget_of_a_gone_target_is_already_only_with_the_links_digest(tools, rcv):
    """Gone here: `already` when its tombstone holds the digest the link carried; another fact forgotten under the
    id (a restore handed the id out again) is not the same fact (8.8)."""
    from holomem.bridge_store import _digest

    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    call(tools, "memory_forget", fact_id=fact)
    mine = {"version_id": 1, "digest": _digest(tools.store, TEXT)}
    other = {"version_id": 1, "digest": "0" * 64}
    assert rcv.apply(op(rcv, "forget", fact, identity=mine, expect_group=[]))["result"] == "already"
    assert rcv.apply(op(rcv, "forget", fact, identity=other, expect_group=[], version=13))["result"] == "not_same_fact"
    nowhere = rcv.apply(op(rcv, "forget", 777, identity=mine, expect_group=[], version=14))
    assert nowhere["result"] == "not_same_fact"


def test_an_end_of_a_fact_ended_at_another_version_is_not_already(tools, rcv):
    """`already` only for a target ended at the version the link agreed (8.8); ended after a local change, it is
    not in the agreed state: `changed_since`."""
    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    agreed = expect_of(tools.store, fact)
    call(tools, "memory_change", fact_id=fact, content=LOCAL)
    call(tools, "memory_end", fact_id=fact)
    answer = rcv.apply(op(rcv, "end", fact, expect=agreed, valid_to=tools.store.today(), valid_to_exact=True))
    assert answer["result"] == "changed_since"


def test_a_revert_does_not_bring_a_forgotten_text_back(tools, rcv):
    """The text a fact had before was said again here as another fact, and the person forgot that one: the source's
    revert would make it current again. The person's forget stands, as for an add or a change of that text."""
    fact = call(tools, "memory_add", content=TEXT, origin="said")["fact_id"]
    first = expect_of(tools.store, fact)["version_id"]
    call(tools, "memory_change", fact_id=fact, content=TEXT_2, origin="said")
    again = tools.store.add_fact(TEXT)
    call(tools, "memory_forget", fact_id=again)
    assert tools.store.forgotten_match(TEXT) is not None
    answer = rcv.apply(op(rcv, "revert", fact, expect=expect_of(tools.store, fact), restore_of=first))
    assert answer["result"] == "forgotten_here"
    assert rows(tools.store, "SELECT content FROM facts") == [{"content": TEXT_2}]
    assert rcv.receipt(answer["op_id"])["result"] == "forgotten_here"
