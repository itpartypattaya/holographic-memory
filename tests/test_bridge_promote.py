"""Phase F4 of the fact bridge `bridge/1` (docs/bridge.md 3.3, 12, 13, 14): holomem's inbox as the receiving store,
and promote — moving an inbox fact on into holomem's main store when the owner allows it.

Requirements, in the user's words:
- what the other side sends lands in a quarantine: holomem's recall, its tools, its hooks and its export never show
  it, a dream never lists it, and nothing makes vectors of it (T-PRIV-07, 12.5);
- a fact moves on only as the revision the owner allowed: changed before or during the move, it stays where it is
  and becomes a question (T-PRM-01); only the move itself removes the inbox copy, and says so (T-PRM-02);
- a forget made anywhere while a fact is being moved forgets every copy — the source's, the inbox's, the main
  store's (T-PRM-03, T-PRM-04); a crash after any step, or a lost answer, ends in exactly one main copy and no
  inbox copy (T-PRM-05);
- a forget in the inbox, and after the move in the main store, reaches the source (T-FGT-07); a forget of `#12` in
  one store leaves `#12` of the other alone (T-CLN-03).
Every test ends with the no-text check of F3 (journal, reports, status, receipts, every log record).
"""
from __future__ import annotations

import json
import logging
import secrets
import sqlite3

import pytest

from bridge_world import LOCAL, TEXT_A, TEXT_B, TEXT_K, World
from test_bridge_orchestrator import _Logs

pytest.importorskip("numpy")


@pytest.fixture
def logs():
    handler, root = _Logs(), logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    yield handler
    root.removeHandler(handler)
    root.setLevel(level)


@pytest.fixture
def home(tmp_path, monkeypatch, logs):
    from test_bridge_f1_store import ROOT

    monkeypatch.setenv("HOLOMEM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    return tmp_path


@pytest.fixture
def w(home, logs):
    world = World(home, main=True)
    with world.store("main") as s:
        s.add_fact(TEXT_K)  # the person's own fact: main:#1
    yield world
    world.assert_clean(logs.text.encode("utf-8"))


def kinds(world, since=0):
    return [kind for _label, kind in world.applied(since)]


def ready(w, text=TEXT_A) -> tuple[int, int]:
    a, b = w.linked(text)
    w.allow_move(b)
    return a, b


def main_ids(w, text) -> list[int]:
    return [r["fact_id"] for r in w.rows("main", "SELECT fact_id FROM facts WHERE content = ?", (text,))]


def promoted(w) -> tuple[int, int, int]:
    a, b = ready(w)
    assert w.sync().code == "ok"
    (m,) = main_ids(w, TEXT_A)
    return a, b, m


# -- 13: the move ----------------------------------------------------------------------------------------------------

def test_a_fact_allowed_to_move_on_is_moved_into_the_main_store(w):
    a, b = ready(w)
    sent = len(w.requests)
    report = w.sync()
    assert report.code == "ok" and kinds(w, sent) == ["promote_add", "promote_bind", "promote_clear"]
    assert [r["op"] for label, r in w.requests[sent:] if label == "inbox" and r["op"] == "export"] == ["export"]
    (m,) = main_ids(w, TEXT_A)
    assert w.head("inbox", b)["status"] == "forgotten"
    link = w.link()
    main_base = w.pair() and _base(w, "main")
    assert (link["b_store"], link["b_fact"], link["b"]) == ("main", m, f"{main_base}:{m}")
    assert link["origin_b"] == f"{_base(w, 'inbox')}:{b}" and link["promote"] is None and link["state"] == "active"
    added = [r for r in w.receipts("main") if r["kind"] == "promote_add"]
    assert len(added) == 1 and (link["agreed_b_version"], link["agreed_b_fp"]) == (added[0]["target_version_after"],
                                                                                  added[0]["target_fp_after"])
    bind, clear = [r for r in w.receipts("inbox") if r["kind"].startswith("promote_")]
    assert bind["peer"] == f"{main_base}:{m}@{added[0]['target_version_after']}" and bind["result"] == "bound"
    assert clear["result"] == "moved" and set(clear["flags"].split(",")) == {"moved", "target_forgotten"}
    sent = len(w.requests)
    assert w.sync().operations == 0 and kinds(w, sent) == [], "the moved copy's tombstone is no forget of the link"
    assert w.head("src", a)["status"] == "current"
    # after the move the link names the main copy, and a source's edit still reaches it (8.8: the main store takes
    # the edits of a fact promoted there)
    w.edit("src", "change", a, TEXT_B, approve=True)
    sent = len(w.requests)
    assert w.sync().code == "ok"
    assert w.applied(sent) == [("main", "change")] and w.text_of("main", m) == TEXT_B


def _base(w, label) -> str:
    with w.journal() as j:
        return {s["label"]: s["base_id"] for s in j.stores()}[label]


def test_t_prm_01_an_inbox_copy_changed_during_the_move_stays_and_is_a_question(w):
    a, b = ready(w)

    def hook(label, request):
        if request["op"] == "apply" and request["ops"][0]["kind"] == "promote_bind":
            w.edit("inbox", "correct", b, LOCAL)  # between step 0 and step 2

    w.hooks.append(hook)
    report = w.sync()
    w.hooks.remove(hook)
    assert report.results["changed_since"] == 1 and kinds(w)[-2:] == ["promote_add", "promote_bind"]
    assert main_ids(w, TEXT_A) != [] and main_ids(w, LOCAL) == [], "the main copy is the approved revision"
    assert w.text_of("inbox", b) == LOCAL and w.link()["promote"] == "added"
    assert [(q["kind"], q["code"]) for q in w.questions()] == [("promote_refused", "changed_since")]
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == [], "asked once"


def test_t_prm_01_an_inbox_copy_changed_after_the_owner_allowed_it_is_not_moved(w):
    from holomem.bridge.endpoint import answer as endpoint

    a, b = ready(w)
    w.edit("src", "change", a, TEXT_B, approve=True)  # the inbox copy moves on before step 0 reads it
    w.sync()
    w.sync()
    assert w.text_of("inbox", b) == TEXT_B and main_ids(w, TEXT_A) == main_ids(w, TEXT_B) == []
    assert not [k for k in kinds(w) if k.startswith("promote_")]
    import json

    raw = json.dumps({"protocol": "bridge/1", "op": "export", "pair": "p1", "generation": 1, "linked": [],
                      "store": _base(w, "inbox"), "candidates": True, "purpose": "promote"}).encode()
    status, got = endpoint(raw, w.paths["inbox"])
    assert status == 0 and got["facts"] == [{"fact_id": b, "status": "changed_since_approval",
                                             "version_id": w.head("inbox", b)["version_id"]}]


# -- T-PRM-02: only the move removes the inbox copy, and says so --------------------------------------------------------

def _receiver(store):
    from holomem.bridge_store import Receiver, header

    head = header(store, "p1")
    return Receiver(store, pair="p1", generation=head["generation"], epoch=head["epoch"], src_side="holomem",
                    dst_base=head["base_id"])


def _oid() -> str:
    return "op1:" + secrets.token_hex(32)


def _bind_clear(rcv, store, fact):
    from holomem.bridge_store import state

    now = state(store, fact)
    expect = {k: now[k] for k in ("fact_id", "version_id", "fingerprint", "status")}
    src = {"src": f"{rcv.dst_base}:{fact}@{now['version_id']}", "src_fingerprint": now["fingerprint"],
           "target": fact, "expect": expect}
    bind = {"op_id": _oid(), "kind": "promote_bind", **src, "main": f"{'d' * 32}:7@9", "main_op": _oid()}
    clear = {"op_id": _oid(), "kind": "promote_clear", **src, "bind_op": bind["op_id"]}
    return bind, clear


def test_t_prm_02_moved_is_set_only_by_the_clear_that_deletes_the_expected_copy(w):
    for text in (TEXT_A, TEXT_B, LOCAL):
        w.add(text)
    w.sync()
    facts = {ln["a_fact"]: ln["b_fact"] for ln in w.links()}
    one, two, three = sorted(facts.values())
    for fact in (one, two):
        w.allow_move(fact)
    flags = lambda s, oid: s.read("SELECT flags FROM bridge_receipts WHERE op_id = ?", (oid,))[0][0]  # noqa: E731
    with w.store("inbox") as s:
        rcv = _receiver(s)
        bind, clear = _bind_clear(rcv, s, one)
        assert rcv.apply({**clear, "op_id": _oid(), "bind_op": _oid()})["result"] == "not_approved"  # no step 2
        assert rcv.apply(bind)["result"] == "bound"
        assert s.read("SELECT peer FROM bridge_receipts WHERE op_id = ?", (bind["op_id"],))[0][0] == bind["main"]
        got = rcv.apply(clear)
        assert got["result"] == "moved" and got["target"]["status"] == "forgotten"
        assert set(flags(s, clear["op_id"]).split(",")) == {"moved", "target_forgotten"}
        again = rcv.apply({**clear, "op_id": _oid()})
        assert again["result"] == "already" and "moved" not in flags(s, again["op_id"])
        # the owner forgot the copy before step 3: no flag, the forget is the owner's
        bind, clear = _bind_clear(rcv, s, two)
        assert rcv.apply(bind)["result"] == "bound"
        s.forget_fact(two)
        got = rcv.apply(clear)
        assert got["result"] == "user_forgotten" and "moved" not in flags(s, clear["op_id"])
        # changed before step 3: kept, no flag
        bind, clear = _bind_clear(rcv, s, three)
        assert rcv.apply(bind)["result"] == "not_approved", "no move approval: not bound"
        from holomem.bridge_store import record_move

        record_move(s, "p1", three)
        bind = {**bind, "op_id": _oid()}
        clear = {**clear, "bind_op": bind["op_id"]}
        assert rcv.apply(bind)["result"] == "bound"
        s.correct_fact(three, TEXT_K)
        got = rcv.apply(clear)
        assert got["result"] == "changed_since" and flags(s, clear["op_id"]) == ""
        assert s.read("SELECT content FROM facts WHERE fact_id = ?", (three,))[0][0] == TEXT_K


def test_t_prm_03_the_owner_forgetting_the_inbox_copy_mid_move_forgets_every_copy(w):
    a, b = ready(w)

    def hook(label, request):
        if request["op"] == "apply" and request["ops"][0]["kind"] == "promote_clear":
            w.edit("inbox", "forget", b)

    w.hooks.append(hook)
    report = w.sync()
    w.hooks.remove(hook)
    assert report.results["user_forgotten"] == 1
    assert w.head("src", a)["status"] == "forgotten" and main_ids(w, TEXT_A) == []
    assert w.link()["state"] == "forgotten" and w.questions() == []


@pytest.mark.parametrize("step", ["promote_bind", "promote_clear"])
@pytest.mark.parametrize("where", ["src", "inbox", "main"])
def test_t_prm_04_a_forget_anywhere_before_the_move_is_done_forgets_every_copy(w, step, where):
    a, b = ready(w)
    w.lose(step, how="drop")
    assert w.sync().code == "transport_failed"
    (m,) = main_ids(w, TEXT_A)
    w.edit(where, "forget", {"src": a, "inbox": b, "main": m}[where])
    sent = len(w.requests)
    w.sync()
    assert sorted(kinds(w, sent)) == ["forget", "forget"]
    for label, fact in (("src", a), ("inbox", b), ("main", m)):
        assert w.head(label, fact)["status"] == "forgotten", label
    assert w.link()["state"] == "forgotten"
    assert w.head("main", 1)["status"] == "current", "main:#1 is another fact"


@pytest.mark.parametrize("how", ["lose", "drop"])
@pytest.mark.parametrize("step", ["promote_add", "promote_bind", "promote_clear"])
def test_t_prm_05_a_crash_after_any_step_ends_in_one_main_copy_and_no_inbox_copy(w, step, how):
    a, b = ready(w)
    w.lose(step, how=how)
    assert w.sync().code == "transport_failed"
    assert w.sync().code == "ok"
    assert len(main_ids(w, TEXT_A)) == 1, "no duplicate"
    assert w.head("inbox", b)["status"] == "forgotten", "no orphan"
    link = w.link()
    assert (link["b_store"], link["promote"], link["state"]) == ("main", None, "active") and w.questions() == []
    sent = len(w.requests)
    assert w.sync().operations == 0 and kinds(w, sent) == []


# -- 12.1: forgets that reach the source; 12.4: each store by its own tombstones --------------------------------------

def test_t_fgt_07_a_forget_in_the_inbox_reaches_the_source(w):
    a, b = w.linked()
    w.edit("inbox", "forget", b)
    sent = len(w.requests)
    w.sync()
    assert w.applied(sent) == [("src", "forget")] and w.head("src", a)["status"] == "forgotten"


def test_t_fgt_07_a_forget_in_the_main_store_after_the_move_reaches_the_source(w):
    a, b, m = promoted(w)
    w.edit("main", "forget", m)
    sent = len(w.requests)
    w.sync()
    assert w.applied(sent) == [("src", "forget")] and w.head("src", a)["status"] == "forgotten"
    assert w.link()["state"] == "forgotten"


def test_t_cln_03_the_same_number_in_inbox_and_main_are_two_facts(w):
    a, b = w.linked()
    assert b == 1 and w.text_of("main", 1) == TEXT_K, "inbox:#1 and main:#1"
    w.edit("src", "forget", a)
    w.sync()
    assert w.head("inbox", 1)["status"] == "forgotten" and w.head("main", 1)["status"] == "current"


def test_t_cln_03_a_forget_mid_move_takes_the_main_copy_not_mains_same_number(w):
    a, b = ready(w)
    w.lose("promote_bind", how="drop")
    w.sync()
    (m,) = main_ids(w, TEXT_A)
    assert b == 1 and m != 1
    w.edit("src", "forget", a)
    w.sync()
    assert w.head("main", m)["status"] == "forgotten" and w.head("inbox", 1)["status"] == "forgotten"
    assert w.head("main", 1)["status"] == "current" and w.text_of("main", 1) == TEXT_K
    w.edit("main", "forget", 1)  # the person's own main:#1: nothing of the bridge's moves
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == []


# -- 3.3, 12.5, 14: the inbox is a quarantine ------------------------------------------------------------------------

def test_t_priv_07_the_inbox_is_nowhere_a_dream_or_recall_looks(w):
    from holomem import config
    from holomem.bridge.orchestrator import PairError, create_pair, inbox_path
    from holomem.engine.home import home

    inbox = w.paths["inbox"].resolve()
    assert inbox == inbox_path("p1").resolve() == (home() / "bridge" / "p1" / "inbox.db").resolve()
    # agent-dreaming's profiles: the configured store and projects/*.db (dreamem/config.py); recall: the same two
    assert inbox != config.load().db_path.resolve() and inbox not in {p.resolve() for p in (home() / "projects").glob("*.db")}
    assert inbox.parent.name == "p1" and inbox.parent.parent.name == "bridge"
    for path in (home() / "projects" / "x.db", home() / "memory_store.db", home() / "bridge" / "p2" / "inbox.db"):
        with pytest.raises(PairError) as refused:  # pair p3's inbox can only be bridge/p3/inbox.db
            create_pair("p3", [{"label": "s", "side": "hermes", "role": "source", "path": str(w.paths["src"]),
                                "endpoint": {"local": ["x"]}},
                               {"label": "r", "side": "holomem", "role": "receiver", "path": str(path)}],
                        ["hermes->holomem"])
        assert refused.value.code == "inbox_path"


def test_the_inbox_makes_no_vectors_even_when_opened_again(w):
    w.linked(TEXT_A)
    w.add(TEXT_B)
    w.sync()
    w.sync()  # the inbox opened again by begin_run: an open re-encodes facts without a vector elsewhere
    con = sqlite3.connect(w.paths["inbox"])
    try:
        assert con.execute("SELECT COUNT(*) FROM facts").fetchone()[0] == 2
        assert con.execute("SELECT COUNT(*) FROM facts WHERE hrr_vector IS NOT NULL").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM memory_banks").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM fact_embeddings").fetchone()[0] == 0
    finally:
        con.close()


def test_the_inbox_is_never_recalled_by_holomems_read_paths(home, logs, capfdbinary):
    """holomem's tools, hooks and export read the store of the session — its main store here — and never the
    inbox: the inbox's fact is on none of them, while the main store's own fact is (the control)."""
    import json

    from holomem import config
    from holomem.__main__ import main as cli
    from holomem.hooks import main as hook
    from holomem.memory import Context, open_memory
    from holomem.state import State
    from holomem.tools import Tools

    w = World(home)
    a, b = w.linked(TEXT_A)
    assert w.text_of("inbox", b) == TEXT_A
    cfg = config.load()
    ctx = Context(client="claude-code", session_id="s1")
    memory = open_memory(cfg, ctx)
    tools = Tools(memory, ctx, State(cfg.state_path))
    try:
        own = tools.call("memory_add", {"content": TEXT_K, "origin": "said"})[0]["fact_id"]
        out = {}
        for name, args in (("memory_search", {"query": "test router room"}), ("memory_search", {"query": "Marker"}),
                           ("memory_probe", {"entity": "router"}), ("memory_related", {"entity": "router"}),
                           ("memory_history", {"fact_id": b}), ("memory_list", {}), ("memory_reason",
                                                                                     {"entities": ["router"]}),
                           ("memory_review", {}), ("memory_contradict", {}), ("memory_entities", {}),
                           ("memory_export", {}), ("memory_stats", {})):
            out[f"{name} {args}"] = json.dumps(tools.call(name, args)[0], ensure_ascii=False)
    finally:
        memory.store.close()
    capfdbinary.readouterr()
    prompt = {"prompt": "Where is the test router, and the test printer?", "session_id": "s2", "cwd": str(home)}
    for event in ("user-prompt", "session-start"):
        hook(event, "claude-code", json.dumps(prompt).encode("utf-8"))
        out[f"hook {event}"] = capfdbinary.readouterr().out.decode("utf-8", "replace")
    cli(["export"])
    out["holomem export"] = capfdbinary.readouterr().out.decode("utf-8", "replace")
    for where, text in out.items():
        assert TEXT_A not in text, where
    assert own == b, "the same number in the main store is the person's own fact"
    for where in ("memory_search {'query': 'Marker'}", "memory_list {}", "memory_export {}", "holomem export"):
        assert TEXT_K in out[where], where  # the read path does read a store
    w.assert_clean(logs.text.encode("utf-8"))


def test_e2e_a_move_through_the_endpoint_processes(w):
    a, b = ready(w)
    report = w.sync(call=None)
    assert report.code == "ok" and report.kinds == {"promote_add": 1, "promote_bind": 1, "promote_clear": 1}
    assert report.results == {"added": 1, "bound": 1, "moved": 1}
    assert len(main_ids(w, TEXT_A)) == 1 and w.head("inbox", b)["status"] == "forgotten"
    assert w.link()["b_store"] == "main"


def test_the_main_store_takes_edits_only_of_a_fact_promoted_there(w):
    """8.8: the main store is no receiver; it takes a source's edit of a promoted fact, and refuses the same edit
    aimed at a fact of the person's own (no promote_add receipt), as a whole, nothing written."""
    from pathlib import Path

    from holomem.bridge.endpoint import answer

    a, _b, m = promoted(w)
    w.edit("src", "change", a, TEXT_B, approve=True)
    sent = len(w.requests)
    w.sync()
    (doc,) = [r for label, r in w.requests[sent:] if label == "main" and r["op"] == "apply"
              and r["ops"][0]["kind"] == "change"]
    assert w.text_of("main", m) == TEXT_B
    own = main_ids(w, TEXT_K)[0]
    aimed = json.loads(json.dumps(doc))
    aimed["ops"][0]["target"] = own
    aimed["ops"][0]["expect"]["fact_id"] = own
    receipts = len(w.receipts("main"))
    status, got = answer(json.dumps(aimed).encode("utf-8"), Path(w.paths["main"]))
    assert (status, got) == (2, {"protocol": "bridge/1", "error": {"code": "not_a_receiver"}})
    assert w.text_of("main", own) == TEXT_K and len(w.receipts("main")) == receipts


def test_a_promote_that_found_the_text_already_there_lets_no_edit_into_the_persons_fact(w):
    """A promote_add answered `exists` moved nothing: the main store's fact is the person's own, and a source's edit
    aimed at it is refused as a whole (8.8: only a promote_add receipt with result `added` counts)."""
    from pathlib import Path

    from holomem.bridge.endpoint import answer

    with w.store("main") as s:
        own = s.add_fact(TEXT_A)  # the person already holds this text
    a, _b = ready(w)
    w.sync()
    assert [r["result"] for r in w.receipts("main") if r["kind"] == "promote_add"] == ["exists"]
    w.edit("src", "change", a, TEXT_B, approve=True)
    sent = len(w.requests)
    w.sync()
    (doc,) = [r for label, r in w.requests[sent:] if label == "inbox" and r["op"] == "apply"
              and r["ops"][0]["kind"] == "change"]
    aimed = json.loads(json.dumps(doc))
    aimed["dst_base"] = _base(w, "main")
    aimed["ops"][0]["target"] = own
    aimed["ops"][0]["expect"]["fact_id"] = own
    receipts = len(w.receipts("main"))
    status, got = answer(json.dumps(aimed).encode("utf-8"), Path(w.paths["main"]))
    assert (status, got) == (2, {"protocol": "bridge/1", "error": {"code": "not_a_receiver"}})
    assert w.text_of("main", own) == TEXT_A and len(w.receipts("main")) == receipts
