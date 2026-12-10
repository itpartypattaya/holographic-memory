"""The orchestrator after a crash, a lost answer, a frozen pair or an old journal, and the owner's answers to its
questions (docs/bridge.md 9.5, 10.4, 12, 13; review of F2–F7 on holomem).

Requirements, in the user's words:
- moving a fact from the inbox into the main store is never taken for a forget: not after a lost answer, a frozen
  pair and a re-bind, not after the journal was put back from an older copy — the source and the main copy stay
  (13, T-PRM-02);
- the orchestrator killed between two writes of its journal leaves it as it was before that step; the next run looks
  the operation up and ends where an uninterrupted run would: no orphan copy in the main store, no broken link, no
  copy of its own taken for a foreign one (T-PRM-05, T-RCV-01);
- a pair whose inbox holds the owner's decisions about moving can be re-bound (T-EPO-06);
- a re-bind keeps a link only where the receiver still has that fact (10.4);
- every question the journal asks can be answered (`holomem bridge answer`), and the next run does what was chosen.
Every test ends with the no-text check of F3 (journal, reports, status, receipts, every log record).
"""
from __future__ import annotations

import json
import shutil
import sqlite3

import pytest

from bridge_world import LOCAL, PAIR, TEXT_A, TEXT_B, TEXT_C, TEXT_K, World
from test_bridge_orchestrator import _Logs, blocked_rewrite, restored_reuse

pytest.importorskip("numpy")


class Killed(BaseException):
    """The orchestrator's process ends here (Ctrl+C, a closed terminal, a task's timeout)."""


@pytest.fixture
def logs():
    import logging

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
    world = World(home)
    yield world
    world.assert_clean(logs.text.encode("utf-8"))


@pytest.fixture
def wm(home, logs):
    world = World(home, main=True)
    with world.store("main") as s:
        s.add_fact(TEXT_K)
    yield world
    world.assert_clean(logs.text.encode("utf-8"))


def ready(w, text=TEXT_A) -> tuple[int, int]:
    a, b = w.linked(text)
    w.allow_move(b)
    return a, b


def main_ids(w, text) -> list[int]:
    return [r["fact_id"] for r in w.rows("main", "SELECT fact_id FROM facts WHERE content = ?", (text,))]


def freeze_by_restoring_the_source(w, copy: bytes) -> None:
    w.restore("src", copy)
    assert w.sync().code == "frozen"


def journal_copy(w) -> bytes:
    return w.journal_path.read_bytes()


def put_journal_back(w, data: bytes) -> None:
    for suffix in ("-journal", "-wal", "-shm"):
        w.journal_path.with_name(w.journal_path.name + suffix).unlink(missing_ok=True)
    w.journal_path.write_bytes(data)


def kill_at(monkeypatch, method: str, when=lambda fields: True):
    from holomem.bridge.journal import Journal

    real = getattr(Journal, method)

    def dying(self, *args, **fields):
        if when(fields):
            raise Killed()
        return real(self, *args, **fields)

    monkeypatch.setattr(Journal, method, dying)


# -- 13 / T-PRM-02: a promote's cleanup is never a forget ---------------------------------------------------------------

def test_a_rebind_settles_a_lost_promote_clear_from_the_inbox_receipt(wm):
    a, b = ready(wm)
    copy = wm.copy_of("src")
    wm.lose("promote_clear")
    assert wm.sync().code == "transport_failed"
    (m,) = main_ids(wm, TEXT_A)
    freeze_by_restoring_the_source(wm, copy)
    assert wm.orch().rebind().code == "ok"
    link = wm.link()
    assert (link["b_store"], link["b_fact"], link["promote"]) == ("main", m, None), "settled by the rebind itself"
    sent = len(wm.requests)
    assert wm.sync().code == "ok" and wm.applied(sent) == []
    assert wm.head("src", a)["status"] == "current" and wm.head("main", m)["status"] == "current"


def test_an_older_journal_mid_promote_takes_moved_from_the_inbox_not_for_a_forget(wm):
    taken: dict = {}

    def hook(label, request):  # the journal as it was before step 2 was sent
        if request["op"] == "apply" and request["ops"][0]["kind"] == "promote_bind" and not taken:
            taken["journal"] = journal_copy(wm)

    a, b = ready(wm)
    wm.hooks.append(hook)
    assert wm.sync().code == "ok"
    wm.hooks.remove(hook)
    (m,) = main_ids(wm, TEXT_A)
    put_journal_back(wm, taken["journal"])  # it says: promote added, step 2 sent, nothing of step 3
    sent = len(wm.requests)
    assert wm.sync().code == "ok"
    assert [kind for _l, kind in wm.applied(sent) if kind == "forget"] == []
    assert wm.head("src", a)["status"] == "current" and wm.head("main", m)["status"] == "current"
    assert wm.link()["b_store"] == "main"


def test_a_journal_from_before_the_promote_never_forgets_the_moved_fact(wm):
    a, b = ready(wm)
    old = journal_copy(wm)  # linked, the move allowed, no promote yet
    assert wm.sync().code == "ok"
    (m,) = main_ids(wm, TEXT_A)
    put_journal_back(wm, old)  # the inbox copy is gone, and this journal knows of no promote
    sent = len(wm.requests)
    assert wm.sync().code == "ok"
    assert [kind for _l, kind in wm.applied(sent)] == [], "nothing carried"
    assert wm.head("src", a)["status"] == "current" and wm.head("main", m)["status"] == "current"
    assert [q["kind"] for q in wm.questions()] == ["moved_unknown"]


# -- T-PRM-05 / T-RCV-01: killed between two writes of the journal -----------------------------------------------------

def test_killed_after_promote_add_is_confirmed_leaves_no_orphan(wm, monkeypatch):
    a, b = ready(wm)
    with monkeypatch.context() as mp:
        kill_at(mp, "set_link", lambda fields: fields.get("promote") == "added")
        with pytest.raises(Killed):
            wm.sync()
    (m,) = main_ids(wm, TEXT_A)
    assert wm.sync().code == "ok"
    assert main_ids(wm, TEXT_A) == [m] and wm.link()["b_store"] == "main", "recovered, not added again"
    wm.edit("src", "forget", a)
    wm.sync()
    assert wm.head("main", m)["status"] == "forgotten", "a forget at the source reaches the main copy"


def test_killed_between_the_new_link_and_its_agreed_state_leaves_a_working_pair(w, monkeypatch):
    w.add(TEXT_A)
    with monkeypatch.context() as mp:
        kill_at(mp, "set_link")
        with pytest.raises(Killed):
            w.sync()
    assert w.sync().code == "ok" and w.sync().code == "ok"
    link = w.link()
    assert link["state"] == "active" and link["agreed_a_version"] is not None and link["kind"] == "own"


def test_killed_before_the_link_is_made_keeps_the_copy_its_own(w, monkeypatch):
    w.add(TEXT_A)
    with monkeypatch.context() as mp:
        kill_at(mp, "add_link")
        with pytest.raises(Killed):
            w.sync()
    assert w.sync().code == "ok"
    assert w.link()["kind"] == "own", "the copy this bridge made is not a foreign link"
    assert w.rows("inbox", "SELECT COUNT(*) AS n FROM facts WHERE content = ?", (TEXT_A,))[0]["n"] == 1


def test_killed_after_begin_run_answers_does_not_freeze_the_next_run(w, monkeypatch):
    """Held by the repeat of begin_run (8.5), not by a journal transaction: a regression check."""
    w.add(TEXT_A)
    with monkeypatch.context() as mp:
        kill_at(mp, "set_store", lambda fields: "epoch" in fields)
        with pytest.raises(Killed):
            w.sync()
    assert w.sync().code == "ok"


# -- T-EPO-06 with a main store and move decisions ----------------------------------------------------------------------

def test_t_epo_06_a_pair_whose_inbox_holds_move_decisions_can_be_rebound(wm):
    from holomem.bridge import approvals

    from holomem.bridge_store import record_approval, state

    a, b = ready(wm)
    wm.add(TEXT_B)
    assert wm.sync().code == "ok"  # moves A on, sends B
    b2 = [ln for ln in wm.links() if ln["b_store"] == "inbox"][0]["b_fact"]
    c, b3 = wm.linked(TEXT_C)
    copy = wm.copy_of("src")
    assert wm.sync().code == "ok"  # a run the restored source will not have seen
    wm.allow_move(b2)  # a move waits in the inbox
    with wm.store("inbox") as s:  # and the owner said "none" to moving another
        record_approval(s, PAIR, b3, state(s, b3)["fingerprint"], "exclude")
    freeze_by_restoring_the_source(wm, copy)
    report = wm.orch().rebind()
    assert report.code == "ok", report.text()
    assert report.text().count("unlinked 0") == 1
    assert wm.sync().code == "ok"
    assert len(main_ids(wm, TEXT_B)) == 1 and approvals.candidates(PAIR, now=None)["move"]["pending"] == 0


# -- 10.4: a re-bind verifies the receiver ---------------------------------------------------------------------------------

def test_a_rebind_unlinks_a_link_whose_receiver_fact_was_merged_away(w):
    a, b = w.linked(TEXT_A)
    copy = w.copy_of("src")
    with w.store("inbox") as s:
        keep = s.add_fact(LOCAL)
        s.merge_facts(keep, [b], accept_loss=True)
    w.sync()
    freeze_by_restoring_the_source(w, copy)
    assert w.orch().rebind().code == "ok"
    assert w.link()["state"] == "unlinked"


# -- small ones ------------------------------------------------------------------------------------------------------

def test_a_cleanup_refused_before_any_receipt_records_no_last_op_and_freezes(w, monkeypatch):
    a, b = w.linked()
    w.edit("src", "forget", a)
    with monkeypatch.context() as m:
        blocked_rewrite(m)
        w.sync()
    assert "cleanup pending" in w.status()

    def hook(label, request):  # another orchestrator moved the inbox's epoch on
        if label == "inbox" and request["op"] == "apply" and request["ops"][0]["kind"] == "forget":
            con = sqlite3.connect(w.paths["inbox"])
            with con:
                con.execute("UPDATE meta SET value = value + 1 WHERE key = 'bridge_epoch:p1'")
            con.close()

    w.hooks.append(hook)
    report = w.sync()
    w.hooks.remove(hook)
    with w.journal() as j:
        last = {s["label"]: s["last_op"] for s in j.stores()}["inbox"]
        cleanup_ops = [i["op_id"] for i in j.intents() if (i["detail"] or {}).get("cleanup")]
    assert last not in cleanup_ops, "no receipt there: not the store's last operation"
    assert report.code == "frozen" and w.pair()["frozen_reason"] == "epoch_mismatch"


def test_an_export_without_generation_is_answered(w):
    from holomem.bridge.endpoint import answer

    w.linked()
    base = w.link()["a"].split(":")[0]
    doc = {"protocol": "bridge/1", "op": "export", "pair": PAIR, "store": base, "linked": []}
    status, got = answer(json.dumps(doc).encode("utf-8"), w.paths["src"])
    assert status == 0 and "facts" in got


def test_a_receiving_store_is_made_only_after_the_same_store_check(home, logs):
    from holomem.bridge_store import identify

    w = World(home, two_sources=True)
    with w.store("src") as s:
        identify(s, "elsewhere")
    shutil.copyfile(w.paths["src"], w.paths["src2"])  # two sources that are one file
    report = w.sync()
    assert report.code == "same_store"
    assert not w.paths["inbox"].exists(), "nothing made, nothing written"
    assert not [r for _l, r in w.requests if r.get("create")]


# -- the owner's answers (holomem bridge answer) -------------------------------------------------------------------------

def _question(w, kind) -> dict:
    (q,) = [q for q in w.questions() if q["kind"] == kind]
    return q


def two_edits(w) -> tuple[int, int]:
    a, b = w.linked(TEXT_A)
    w.edit("inbox", "change", b, LOCAL)
    w.edit("src", "change", a, TEXT_B, approve=True)
    w.sync()
    return a, b


def test_two_edits_take_source_writes_the_source_over_the_receivers_edit(w):
    a, b = two_edits(w)
    q = _question(w, "two_edits")
    status = w.status()
    assert f"#{q['question_id']} two_edits" in status and "answer: keep-mine | take-source" in status
    assert w.orch().answer(q["question_id"], "nonsense") == "bad_choice"
    assert w.orch().answer(q["question_id"], "take-source").startswith("#")
    assert w.sync().code == "ok"
    assert w.text_of("inbox", b) == TEXT_B and w.questions() == []


def test_two_edits_keep_mine_keeps_the_receivers_edit_and_asks_no_more(w):
    a, b = two_edits(w)
    w.orch().answer(_question(w, "two_edits")["question_id"], "keep-mine")
    sent = len(w.requests)
    assert w.sync().code == "ok" and w.applied(sent) == []
    assert w.text_of("inbox", b) == LOCAL and w.questions() == [] and w.link()["state"] == "active"
    w.edit("src", "change", a, TEXT_C, approve=True)  # the next edit goes as usual
    w.sync()
    assert w.text_of("inbox", b) == TEXT_C


def test_a_refused_add_retried_or_dropped(w):
    with w.store("inbox") as s:
        s.forget_fact(s.add_fact(TEXT_A))  # the receiver forgot this text before: forgotten_here
    w.add(TEXT_A)
    w.sync()
    q = _question(w, "add_refused")
    w.orch().answer(q["question_id"], "retry")
    sent = len(w.requests)
    w.sync()
    assert [k for _l, k in w.applied(sent)] == ["add"], "asked again by the retry"
    q = _question(w, "add_refused")
    w.orch().answer(q["question_id"], "drop")
    for _ in range(2):
        sent = len(w.requests)
        w.sync()
        assert w.applied(sent) == [] and w.questions() == []


def test_an_unconfirmed_forget_carried_by_the_owners_answer(w):
    a, b = restored_reuse(w)  # the source's tombstone does not name the linked text (T-FGT-01)
    w.sync()
    q = _question(w, "forget_unconfirmed")
    assert "answer: forget-there | unlink" in w.status()
    w.orch().answer(q["question_id"], "forget-there")
    w.sync()
    assert w.head("inbox", b)["status"] == "forgotten" and w.link()["state"] == "forgotten"


def test_unlink_ends_the_link_and_leaves_the_copy(w):
    a, b = restored_reuse(w)
    w.sync()
    w.orch().answer(_question(w, "forget_unconfirmed")["question_id"], "unlink")
    sent = len(w.requests)
    w.sync()
    assert w.applied(sent) == [] and w.link()["state"] == "unlinked" and w.head("inbox", b)["status"] == "current"
    assert w.questions() == []


def test_a_stuck_promote_dropped_takes_the_main_copy_back(wm):
    a, b = ready(wm)

    def hook(label, request):
        if request["op"] == "apply" and request["ops"][0]["kind"] == "promote_bind":
            wm.edit("inbox", "correct", b, LOCAL)  # between step 1 and step 2: changed_since

    wm.hooks.append(hook)
    wm.sync()
    wm.hooks.remove(hook)
    (m,) = main_ids(wm, TEXT_A)
    q = _question(wm, "promote_refused")
    wm.orch().answer(q["question_id"], "drop")
    wm.sync()
    assert wm.head("main", m)["status"] == "forgotten" and wm.link()["promote"] is None
    assert wm.link()["b_store"] == "inbox" and wm.text_of("inbox", b) == LOCAL
    assert wm.head("src", a)["status"] == "current"
    sent = len(wm.requests)
    wm.sync()
    assert wm.applied(sent) == [] and wm.questions() == []


def test_a_rebind_killed_half_way_leaves_the_journal_as_before_and_is_made_again(w, monkeypatch):
    w.linked(TEXT_A)
    copy = w.copy_of("src")
    w.sync()
    freeze_by_restoring_the_source(w, copy)
    before = w.pair()
    with monkeypatch.context() as mp:
        kill_at(mp, "set_link")  # while the links are verified, after the pair got its new generation
        with pytest.raises(Killed):
            w.orch().rebind()
    after = w.pair()
    assert (after["generation"], after["frozen"], after["pair_key"]) == (before["generation"], 1, before["pair_key"])
    assert w.orch().rebind().code == "ok" and w.sync().code == "ok"
