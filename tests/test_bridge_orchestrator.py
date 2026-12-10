"""Phase F3 of the fact bridge `bridge/1` (docs/bridge.md, revision 3): the orchestrator `holomem bridge sync|status|
rebind`, its journal, and the rules it plans by (sections 9-12).

Requirements, in the user's words:
- a fact the owner approved reaches the other side once; a repeat of a run that went well does nothing; two runs never
  run at once (T-RUN-01, T-RUN-03); a store copied over another, or replaced by another file, is never written to
  (T-ID-02, T-ID-05); the same `#12` in two source stores is two facts (T-ID-03);
- a later change, correction, end, resume or revert at the source reaches the copy, only as the last state between two
  runs, and only onto the state the two sides agreed; an edit made on the receiving side is never overwritten: it is a
  question, or nothing when the two edits say the same (T-CMP-01..21);
- a forget reaches the copy on the other side, whichever side it was made on, but only when it is certainly the same
  fact; otherwise, and for foreign links, merged facts and frozen pairs, it waits as a question (T-FGT-*, T-CMP-16..18,
  T-APR-05); a forget is planned before anything is written, so an old packet does not bring the text back (T-RUN-02,
  T-FGT-06); a file rewrite another process blocked is tried again on every run (T-CLN-01, T-CLN-02);
- an answer lost on the way is settled from the store's receipt, never by sending the operation again, and the agreed
  state is what the receipt says, so a correction made there meanwhile stays (T-RCV-01, T-RCV-02, T-RCP-05, T-RCP-07);
  the same transition in two runs is two operations (T-RCP-08);
- a store restored from a backup stops the pair until the owner re-binds it; a forget made in the restored world is
  not carried (T-EPO-*);
- `--dry-run` changes nothing, not even the journal, and creates no lock file (T-DRY-01); nothing the orchestrator
  writes or prints holds fact text (T-PRIV-03, T-WIRE-06 c): every test ends with `assert_clean`.
"""
from __future__ import annotations

import logging

import pytest

from bridge_world import LOCAL, TEXT_A, TEXT_B, TEXT_C, TEXT_CYR, TEXT_K, World, assert_absent

pytest.importorskip("numpy")


class _Logs(logging.Handler):
    """Every log record of the test, all phases, as text (pytest's caplog.text in a teardown sees the teardown
    only)."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(f"{record.name} {record.getMessage()} {record.exc_text or ''}")

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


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
    world = World(home)
    yield world
    world.assert_clean(logs.text.encode("utf-8"))


def kinds(world, since=0):
    return [kind for _label, kind in world.applied(since)]


# -- 11, rows 1-2: new facts --------------------------------------------------------------------------------------

def test_t_cmp_01_a_new_approved_fact_is_added_and_linked(w):
    fact = w.add(TEXT_A)
    report = w.sync()
    assert report.code == "ok" and kinds(w) == ["add"]
    link = w.link()
    assert link["kind"] == "own" and link["a_fact"] == fact and link["state"] == "active"
    assert w.text_of("inbox", link["b_fact"]) == TEXT_A
    receipt = w.receipt("inbox", link["last_op_b"])
    assert (link["agreed_b_version"], link["agreed_b_fp"]) == (receipt["target_version_after"],
                                                               receipt["target_fp_after"])


def test_t_cmp_01_a_text_the_receiver_already_holds_is_linked_not_added_again(home, logs):
    w = World(home, inbox_first=True)
    held = w.add(TEXT_A, "inbox", approve=False)
    w.add(TEXT_A)
    report = w.sync()
    assert report.code == "ok" and kinds(w) == ["add", "link"]
    link = w.link()
    assert (link["kind"], link["b_fact"]) == ("foreign", held)
    assert w.rows("inbox", "SELECT COUNT(*) AS n FROM facts")[0]["n"] == 1, "no second copy"
    w.assert_clean(logs.text.encode("utf-8"))


@pytest.mark.parametrize("how", ["forgotten_here", "past_version_here", "merged_here"])
def test_t_cmp_02_a_text_the_receiver_refuses_is_a_question_and_is_not_sent_again(home, logs, how):
    w = World(home, inbox_first=True)
    with w.store("inbox") as s:
        if how == "forgotten_here":
            s.forget_fact(s.add_fact(TEXT_A))
        elif how == "past_version_here":
            s.change_fact(s.add_fact(TEXT_A), TEXT_B)
        else:
            keep = s.add_fact(TEXT_K)
            s.merge_facts(keep, [s.add_fact(TEXT_A)], accept_loss=True)
        before = [dict(r) for r in s.read("SELECT * FROM fact_versions ORDER BY version_id")]
    w.add(TEXT_A)
    report = w.sync()
    assert kinds(w) == ["add"] and report.results[how] == 1
    assert [(q["kind"], q["code"]) for q in w.questions()] == [("add_refused", how)]
    assert w.links() == []
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == [], "asked once: the same revision is not sent again"
    assert w.rows("inbox", "SELECT * FROM fact_versions ORDER BY version_id") == before
    w.assert_clean(logs.text.encode("utf-8"))


# -- rows 3-8 and 21: changes at the source ------------------------------------------------------------------------

def prior_status(w, fact) -> list[str]:
    return [r["status"] for r in w.rows("inbox", "SELECT status FROM fact_versions WHERE fact_id = ? ORDER BY seq",
                                        (fact,))]


def test_t_cmp_03_a_change_at_the_source_is_a_change_of_the_copy(w):
    a, b = w.linked()
    w.edit("src", "change", a, TEXT_B, approve=True)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == ["change"]
    assert w.text_of("inbox", b) == TEXT_B and prior_status(w, b) == ["changed", "current"]
    assert w.link()["state"] == "active"


def test_t_cmp_04_a_correction_at_the_source_is_a_correction_of_the_copy(w):
    a, b = w.linked()
    w.edit("src", "correct", a, TEXT_B, approve=True)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == ["correct"]
    assert w.text_of("inbox", b) == TEXT_B and prior_status(w, b) == ["corrected", "current"]


def test_t_cmp_05_an_end_travels_without_a_new_approval(w):
    a, b = w.linked()
    approvals = w.rows("src", "SELECT * FROM bridge_approvals")
    w.edit("src", "end", a)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == ["end"]
    assert w.rows("src", "SELECT * FROM bridge_approvals") == approvals, "no approval asked or added"
    src_end = w.rows("src", "SELECT valid_to FROM fact_versions WHERE fact_id = ?", (a,))[0]["valid_to"]
    assert w.head("inbox", b)["status"] == "ended"
    assert w.rows("inbox", "SELECT valid_to FROM fact_versions WHERE fact_id = ?", (b,))[0]["valid_to"] == src_end


def test_t_cmp_06_a_resume_at_the_source_resumes_the_copy(w):
    a, b = w.linked()
    w.edit("src", "end", a)
    w.sync()
    w.edit("src", "resume", a, TEXT_B, approve=True)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == ["resume"]
    assert w.text_of("inbox", b) == TEXT_B and w.head("inbox", b)["status"] == "current"


def test_t_cmp_07_a_revert_to_an_agreed_revision_is_a_revert_of_the_copy(w):
    a, b = w.linked()
    first = w.head("inbox", b)["version_id"]
    w.edit("src", "change", a, TEXT_B, approve=True)
    w.sync()
    w.edit("src", "revert", a)  # back to TEXT_A: its approval stands, no new one
    sent = len(w.requests)
    w.sync()
    ops = w.ops_sent(sent)
    assert [o["kind"] for o in ops] == ["revert"] and ops[0]["restore_of"] == first
    assert w.text_of("inbox", b) == TEXT_A and w.head("inbox", b)["version_id"] == first, "the copy's own revert"


def test_t_cmp_08_a_revert_to_a_revision_never_agreed_waits_for_approval(w):
    a, b = w.linked()
    w.edit("src", "change", a, TEXT_B)  # not approved: never sent
    w.sync()
    w.edit("src", "change", a, TEXT_C, approve=True)
    w.sync()
    assert w.text_of("inbox", b) == TEXT_C
    w.edit("src", "revert", a)  # back to TEXT_B, never agreed, never approved
    sent = len(w.requests)
    report = w.sync()
    assert kinds(w, sent) == [] and report.lines.count("held back: newer_unapproved 1") == 1
    assert w.text_of("inbox", b) == TEXT_C
    with w.store("src") as s:
        w.approve(s, a)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == ["correct"] and w.text_of("inbox", b) == TEXT_B, "treated as a change once approved"


def test_t_cmp_21_only_the_last_state_between_two_runs_travels(w):
    a, b = w.linked()
    w.edit("src", "change", a, TEXT_B, approve=True)
    w.edit("src", "change", a, TEXT_C, approve=True)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == ["change"]
    assert [r["content"] for r in w.rows("inbox", "SELECT content FROM fact_versions WHERE fact_id = ? ORDER BY seq",
                                         (b,))] == [TEXT_A, TEXT_C]


# -- rows 9-13: both sides, echo, foreign ------------------------------------------------------------------------

def test_t_cmp_09_two_different_edits_are_a_question(w):
    a, b = w.linked()
    w.edit("inbox", "correct", b, LOCAL)
    w.edit("src", "change", a, TEXT_B, approve=True)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == []
    assert [(q["kind"], q["code"]) for q in w.questions()] == [("two_edits", "different")]
    assert w.text_of("inbox", b) == LOCAL


def test_t_cmp_10_two_edits_alike_are_adopted_silently(w):
    a, b = w.linked()
    w.edit("inbox", "change", b, TEXT_B)
    w.edit("src", "change", a, TEXT_B, approve=True)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == [] and w.questions() == []
    link = w.link()
    now = w.head("inbox", b)
    assert (link["agreed_b_version"], link["agreed_b_fp"], link["state"]) == (now["version_id"], now["fingerprint"],
                                                                              "active")
    sent = len(w.requests)
    assert w.sync().operations == 0 and kinds(w, sent) == []


def test_t_cmp_11_a_change_at_the_receiver_alone_is_diverged_and_the_next_source_edit_a_question(w):
    a, b = w.linked()
    w.edit("inbox", "correct", b, LOCAL)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == [] and w.link()["state"] == "diverged"
    assert "diverged" in w.status()
    w.edit("src", "change", a, TEXT_B, approve=True)
    w.sync()
    assert [q["kind"] for q in w.questions()] == ["two_edits"] and w.text_of("inbox", b) == LOCAL


def test_t_cmp_12_the_bridges_own_write_is_no_change_at_the_receiver(w):
    a, b = w.linked()
    w.edit("src", "change", a, TEXT_B, approve=True)
    w.sync()
    sent = len(w.requests)
    report = w.sync()
    assert report.operations == 0 and kinds(w, sent) == [] and w.link()["state"] == "active"


def test_t_cmp_13_a_foreign_link_carries_a_change_only_after_the_owner_answers(home, logs):
    w = World(home, inbox_first=True)
    held = w.add(TEXT_A, "inbox", approve=False)
    a = w.add(TEXT_A)
    w.sync()
    w.edit("src", "change", a, TEXT_B, approve=True)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == [] and [q["kind"] for q in w.questions()] == ["foreign_change"]
    assert w.text_of("inbox", held) == TEXT_A
    w.assert_clean(logs.text.encode("utf-8"))


# -- rows 14-15, 19-20: merges, held back, unknown ---------------------------------------------------------------

def test_t_cmp_14_a_source_fact_merged_into_another_is_a_question(w):
    a, b = w.linked()
    origin = w.link()["origin_a"]
    with w.store("src") as s:
        keep = s.add_fact(TEXT_K)
        s.merge_facts(keep, [a], accept_loss=True)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == [] and [q["kind"] for q in w.questions()] == ["source_merged"]
    link = w.link()
    assert (link["state"], link["origin_a"]) == ("merge_question", origin)
    assert w.text_of("inbox", b) == TEXT_A


def test_t_cmp_15_a_copy_merged_at_the_receiver_is_a_question(w):
    a, b = w.linked()
    origin = w.link()["origin_b"]
    with w.store("inbox") as s:
        keep = s.add_fact(TEXT_K)
        s.merge_facts(keep, [b], accept_loss=True)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == [] and [q["kind"] for q in w.questions()] == ["receiver_merged"]
    assert (w.link()["state"], w.link()["origin_b"]) == ("merge_question", origin)
    assert w.text_of("src", a) == TEXT_A


@pytest.mark.parametrize("held", ["excluded", "newer_unapproved"])
def test_t_cmp_19_a_held_back_fact_takes_no_change_but_its_forget(w, held):
    from holomem.bridge_store import add_rule

    a, b = w.linked()
    if held == "excluded":
        with w.store("src") as s:
            # the store is a holomem store (labelled hermes in the pair): its rules are of its own side (5.4)
            add_rule(s, "p1", "holomem->hermes", "exclude_category", "general")
        w.edit("src", "change", a, TEXT_B, approve=True)
    else:
        w.edit("src", "change", a, TEXT_B)
    sent = len(w.requests)
    report = w.sync()
    assert kinds(w, sent) == [] and f"held back: {held} 1" in report.lines
    assert w.text_of("inbox", b) == TEXT_A, "the copy already sent stays"
    w.edit("src", "forget", a)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == ["forget"] and w.head("inbox", b)["status"] == "forgotten"


def test_t_cmp_20_a_source_fact_gone_without_a_tombstone_freezes_the_link(w):
    a, b = w.linked()
    with w.store("src") as s, s._tx():  # deleted by a writer that keeps no tombstone
        for table in ("fact_entities", "facts", "fact_versions"):
            s._write(f"DELETE FROM {table} WHERE fact_id = ?", (a,))
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == [] and w.link()["state"] == "frozen" and w.link()["reason"] == "unknown"
    assert "frozen" in w.status() and w.head("inbox", b)["status"] == "current"


# -- rows 16-18: forgets ------------------------------------------------------------------------------------------

def test_t_cmp_16_a_forget_at_the_source_forgets_the_copy_even_after_an_edit_there(w):
    a, b = w.linked()
    w.edit("inbox", "correct", b, LOCAL)
    w.edit("src", "forget", a)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == ["forget"]
    assert w.head("inbox", b)["status"] == "forgotten" and w.link()["state"] == "forgotten"


def test_t_cmp_17_a_forget_at_the_receiver_is_carried_back_to_the_source(w):
    a, b = w.linked()
    w.edit("inbox", "forget", b)
    sent = len(w.requests)
    w.sync()
    assert w.applied(sent) == [("src", "forget")]
    assert w.head("src", a)["status"] == "forgotten" and w.link()["state"] == "forgotten"
    src_side = [r for label, r in w.requests[sent:] if label == "src" and r["op"] == "apply"
                and r["ops"][0]["kind"] == "forget"][0]["src_side"]
    assert src_side == "holomem", "the side it was made on"


def restored_reuse(w) -> tuple[int, int]:
    """A source restored to a copy taken after its last begin_run, which lacks a fact made since (in the same run,
    before its export): the id is handed out again to a new fact, which is then forgotten (10.2, 12.1)."""
    taken: dict = {}

    def hook(label, request):
        if label == "src" and request["op"] == "export" and not taken:
            taken["copy"] = w.copy_of("src")
            taken["fact"] = w.add(TEXT_A)

    w.hooks.append(hook)
    assert w.sync().code == "ok"
    w.hooks.remove(hook)
    a, b = taken["fact"], w.link()["b_fact"]
    assert w.text_of("inbox", b) == TEXT_A
    w.restore("src", taken["copy"])
    again = w.add(TEXT_C, approve=False)
    assert again == a, "the same id, another fact"
    w.edit("src", "forget", again)
    return a, b


def test_t_cmp_18_a_forget_whose_identity_does_not_hold_is_a_question(w):
    a, b = restored_reuse(w)
    sent = len(w.requests)
    report = w.sync()
    assert report.code == "ok" and kinds(w, sent) == []
    assert [(q["kind"], q["code"]) for q in w.questions()] == [("forget_unconfirmed", "a")]
    assert w.text_of("inbox", b) == TEXT_A, "nothing deleted"


def test_t_fgt_01_a_tombstone_without_a_digest_the_link_carried_forgets_nothing(w):
    a, b = restored_reuse(w)
    w.sync()
    w.sync()
    assert w.head("inbox", b)["status"] == "current" and w.link()["state"] == "active"
    assert "forget_unconfirmed" in w.status()


# -- 12: forgets that wait, forgets in flight, cleanup -------------------------------------------------------------

def freeze_by_restore(w) -> None:
    """The receiver restored to a copy taken before the last run (its begin_run receipt gone): frozen (10.2)."""
    copy = w.copy_of("inbox")
    assert w.sync().code == "ok"
    w.restore("inbox", copy)
    assert w.sync().code == "frozen"


def test_t_fgt_02_a_forget_at_the_source_of_a_frozen_pair_waits(w):
    a, b = w.linked()
    freeze_by_restore(w)
    w.edit("src", "forget", a)
    sent = len(w.requests)
    report = w.sync()
    assert report.code == "frozen" and [r for _l, r in w.requests[sent:] if r["op"] in ("apply", "identify")] == []
    assert w.link()["state"] == "forget_pending" and "forget_pending" in w.status()
    assert w.text_of("inbox", b) == TEXT_A, "nothing deleted"


def test_t_fgt_04_a_foreign_links_forget_is_a_question(home, logs):
    w = World(home, inbox_first=True)
    held = w.add(TEXT_A, "inbox", approve=False)
    a = w.add(TEXT_A)
    w.sync()
    w.edit("src", "forget", a)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == [] and [q["kind"] for q in w.questions()] == ["forget_foreign"]
    assert w.text_of("inbox", held) == TEXT_A
    w.assert_clean(logs.text.encode("utf-8"))


def test_t_fgt_05_a_forgotten_merged_copy_is_a_question(w):
    a, b = w.linked()
    with w.store("inbox") as s:
        keep = s.add_fact(TEXT_K)
        s.merge_facts(keep, [b], accept_loss=True)
    w.sync()
    w.edit("inbox", "forget", b)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == [] and "forget_merged" in [q["kind"] for q in w.questions()]
    assert w.text_of("src", a) == TEXT_A and w.text_of("inbox", keep) == TEXT_K


def test_t_fgt_06_a_packet_that_overtakes_a_forget_is_undone_by_the_next_run(w):
    a = w.add(TEXT_A)

    def hook(label, request):
        if label == "inbox" and request["op"] == "apply" and request["ops"][0]["kind"] == "add":
            w.edit("src", "forget", a)  # while the packet is on its way

    w.hooks.append(hook)
    w.sync()
    w.hooks.remove(hook)
    b = w.link()["b_fact"]
    assert w.text_of("inbox", b) == TEXT_A
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == ["forget"] and w.head("inbox", b)["status"] == "forgotten"


def test_t_apr_05_a_withdrawn_approval_does_not_stop_the_forget(w):
    from holomem.bridge_store import state, withdraw_approval

    a, b = w.linked()
    with w.store("src") as s:
        withdraw_approval(s, "p1", a, state(s, a)["fingerprint"])
    w.sync()
    w.edit("src", "forget", a)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == ["forget"] and w.head("inbox", b)["status"] == "forgotten"


def blocked_rewrite(monkeypatch):
    from holomem.engine.store import MemoryStore

    monkeypatch.setattr(MemoryStore, "scrub", lambda self: False)  # another process holds the file


def test_t_cln_01_a_pending_file_rewrite_is_retried_by_an_empty_run(w, monkeypatch):
    a, b = w.linked()
    w.edit("src", "forget", a)
    with monkeypatch.context() as m:
        blocked_rewrite(m)
        report = w.sync()
    assert "  file rewritten: pending" in report.cleanup and "cleanup pending" in w.status()
    report = w.sync()
    assert report.operations == 0 and "  file rewritten: done" in report.cleanup
    assert "cleanup pending" not in w.status()
    assert w.rows("inbox", "SELECT value FROM meta WHERE key = 'scrub_pending'") == []


def test_t_cln_02_the_report_gives_each_cleanup_state_on_its_own_line(w, monkeypatch):
    a, b = w.linked()
    w.edit("src", "forget", a)
    with monkeypatch.context() as m:
        blocked_rewrite(m)
        pending = w.sync().cleanup
    done = w.sync().cleanup
    for lines, file in ((pending, "pending"), (done, "done")):
        assert lines[1:] == ["  fact deleted: done", f"  file rewritten: {file}",
                             "  backup history: left to the side's maintenance",
                             "  dream caches: left to the side's maintenance"]
        assert lines[0].startswith("cleanup ") and lines[0].endswith(f":{b}:")


# -- 9.5: lost answers ------------------------------------------------------------------------------------------

def setup_for(w, kind: str) -> tuple[int, int | None]:
    """A pair one source edit away from an operation of *kind*: (source fact, receiver fact or None)."""
    if kind == "add":
        return w.add(TEXT_A), None
    if kind == "link":
        w.add(TEXT_A, "inbox", approve=False)
        return w.add(TEXT_A), None
    a, b = w.linked()
    if kind in ("change", "correct"):
        w.edit("src", kind, a, TEXT_B, approve=True)
    elif kind in ("end", "forget"):
        w.edit("src", kind, a)
    elif kind == "resume":
        w.edit("src", "end", a)
        w.sync()
        w.edit("src", "resume", a, TEXT_B, approve=True)
    elif kind == "revert":
        w.edit("src", "change", a, TEXT_B, approve=True)
        w.sync()
        w.edit("src", "revert", a)
    return a, b


@pytest.mark.parametrize("kind", ["add", "link", "change", "correct", "end", "resume", "revert", "forget"])
def test_t_rcv_01_a_lost_answer_is_settled_by_its_receipt_and_a_correction_there_stays(home, logs, kind):
    w = World(home, inbox_first=kind == "link")
    a, _ = setup_for(w, kind)
    w.lose(kind)
    assert w.sync().code == "transport_failed"
    lost = [o for o in w.ops_sent() if o["kind"] == kind][-1]["op_id"]
    receipt = w.receipt("inbox", lost)
    assert receipt is not None, "applied, answer lost"
    with w.journal() as j:
        assert [i["state"] for i in j.intents() if i["op_id"] == lost] == ["sent"]
    b = receipt["target_fact_id"]
    if kind != "forget":  # the target corrected there before the lookup, then the source edits again
        w.edit("inbox", "change" if kind == "end" else "correct", b, LOCAL)
        w.edit("src", "resume" if kind == "end" else "change", a, TEXT_C, approve=True)
    sent = len(w.requests)
    w.sync()
    assert [o["op_id"] for o in w.ops_sent() if o["op_id"] == lost] == [lost], "looked up, never sent again"
    assert any(r["op"] == "lookup" and {"op_id": lost} in r["items"] for _l, r in w.requests[sent:])
    link = w.link()
    if kind == "forget":
        # the rewrite's outcome was lost with the answer: only the cleanup retry goes, a forget of the gone fact
        retry = w.ops_sent(sent)
        assert link["state"] == "forgotten" and [o["kind"] for o in retry] == ["forget"]
        assert w.receipt("inbox", retry[0]["op_id"])["result"] == "already"
    else:
        assert (link["agreed_b_version"], link["agreed_b_fp"]) == (receipt["target_version_after"],
                                                                   receipt["target_fp_after"]), "the receipt's"
        assert kinds(w, sent) == [] and w.text_of("inbox", b) == LOCAL
        assert [q["kind"] for q in w.questions()] == ["foreign_change" if kind == "link" else "two_edits"]
    w.assert_clean(logs.text.encode("utf-8"))


def test_t_rcv_02_without_a_receipt_only_the_forget_made_since_is_sent(w):
    a, b = w.linked()
    w.edit("src", "change", a, TEXT_B, approve=True)
    w.lose("change", how="drop")
    assert w.sync().code == "transport_failed"
    lost = w.ops_sent()[-1]["op_id"]
    w.edit("src", "forget", a)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == ["forget"] and w.head("inbox", b)["status"] == "forgotten"
    assert w.receipt("inbox", lost) is None
    with w.journal() as j:
        assert [(i["state"], i["result"]) for i in j.intents() if i["op_id"] == lost] == [("void", "no_receipt")]


def test_t_rcp_05_a_metadata_change_after_a_lost_answer_is_one_new_operation(w):
    a, b = w.linked()
    w.edit("src", "change", a, TEXT_B, approve=True)
    w.lose("change")
    w.sync()
    lost = w.ops_sent()[-1]["op_id"]
    with w.store("src") as s:
        s.update_fact(a, category="project", touch=False)  # the same version, a new revision
        w.approve(s, a)
    sent = len(w.requests)
    w.sync()
    new = w.ops_sent(sent)
    assert [o["kind"] for o in new] == ["change"] and new[0]["op_id"] != lost
    assert [o["op_id"] for o in w.ops_sent()].count(lost) == 1
    assert w.rows("inbox", "SELECT category FROM facts WHERE fact_id = ?", (b,))[0]["category"] == "project"
    assert w.text_of("inbox", b) == TEXT_B


def test_t_rcp_07_a_lost_answer_then_an_edit_there_does_not_bring_the_old_text_back(w):
    a, b = w.linked()
    w.edit("src", "change", a, TEXT_B, approve=True)
    w.lose("change")
    w.sync()
    w.edit("inbox", "correct", b, LOCAL)
    sent = len(w.requests)
    w.sync()
    assert kinds(w, sent) == [] and w.text_of("inbox", b) == LOCAL and w.link()["state"] == "diverged"


def test_t_rcp_08_end_revert_end_over_three_runs_ends_the_copy_again(w):
    a, b = w.linked()
    ends = []
    for how in ("end", "revert", "end"):
        w.edit("src", how, a)
        sent = len(w.requests)
        w.sync()
        assert kinds(w, sent) == [how]
        ends += [o["op_id"] for o in w.ops_sent(sent) if o["kind"] == "end"]
    assert len(set(ends)) == 2, "the same transition in two runs: two operations"
    assert w.head("inbox", b)["status"] == "ended"
    assert [w.receipt("inbox", oid)["result"] for oid in ends] == ["ended", "ended"]


# -- 10: epoch, last operation, generation -------------------------------------------------------------------------

def applies(w, since: int) -> list[tuple[str, str]]:
    """Every apply sent after *since*, begin_run included."""
    return [(label, o["kind"]) for label, r in w.requests[since:] if r["op"] == "apply" for o in r["ops"]]


def test_t_epo_01_a_forget_of_a_facts_last_version_does_not_freeze_the_pair(w):
    a, b = w.linked()
    w.edit("inbox", "forget", b)  # the newest version of that store, the bridge's own write, gone
    report = w.sync()
    assert report.code == "ok" and not w.pair()["frozen"]
    assert w.head("src", a)["status"] == "forgotten"


def test_t_epo_02_a_source_restored_from_before_the_last_run_freezes_and_forgets_nothing(w):
    assert w.sync().code == "ok"  # the source is in the bridge before the copy is taken
    copy = w.copy_of("src")
    a, b = w.linked()
    w.restore("src", copy)
    again = w.add(TEXT_C, approve=False)
    assert again == a
    w.edit("src", "forget", again)
    sent = len(w.requests)
    report = w.sync()
    assert report.code == "frozen" and w.pair()["frozen_reason"] in ("rolled_back", "epoch_mismatch")
    assert w.pair()["frozen_store"] == "src" and applies(w, sent) == [("src", "begin_run")]
    assert w.text_of("inbox", b) == TEXT_A


def test_t_epo_03_a_restore_with_new_writes_stays_frozen(w):
    a, b = w.linked()
    copy = w.copy_of("inbox")
    w.sync()
    w.restore("inbox", copy)
    w.add(TEXT_K, "inbox", approve=False)  # new local writes on the restored copy
    assert w.sync().code == "frozen" and w.pair()["frozen_reason"] == "rolled_back"
    sent = len(w.requests)
    assert w.sync().code == "frozen" and applies(w, sent) == [], "a frozen pair sends no apply"
    assert w.pair()["frozen"]


def test_t_epo_04_a_copy_taken_after_the_last_confirmed_operation_goes_on(w):
    a, b = w.linked()
    copy = w.copy_of("inbox")
    w.add(TEXT_K, "inbox", approve=False)  # lost with the restore: the bridge never knew it
    w.restore("inbox", copy)
    w.edit("src", "change", a, TEXT_B, approve=True)
    report = w.sync()
    assert report.code == "ok" and not w.pair()["frozen"] and w.text_of("inbox", b) == TEXT_B


def test_t_epo_05_a_receiver_restored_inside_a_run_freezes_it(w):
    a, b = w.linked()
    w.edit("src", "change", a, TEXT_B, approve=True)
    taken: dict = {}

    def hook(label, request):
        if label == "inbox" and request["op"] == "apply":
            if request["ops"][0]["kind"] == "begin_run":
                taken["copy"] = w.copy_of("inbox")
            elif "copy" in taken:
                w.restore("inbox", taken["copy"])  # back to before this run's begin_run

    w.hooks.append(hook)
    report = w.sync()
    assert report.code == "frozen" and w.pair()["frozen_reason"] == "epoch_mismatch"
    change = [o for o in w.ops_sent() if o["kind"] == "change"][0]["op_id"]
    assert w.receipt("inbox", change) is None and w.text_of("inbox", b) == TEXT_A


def test_t_epo_06_a_rebind_keeps_the_links_whose_version_and_digest_hold(w):
    a1, b1 = w.linked(TEXT_A)
    copy = w.copy_of("inbox")
    a2, b2 = w.linked(TEXT_B)
    w.restore("inbox", copy)  # the second copy is gone with its receipt
    assert w.sync().code == "frozen"
    key = w.pair()["pair_key"]
    report = w.orch().rebind()
    assert report.code == "ok" and "links kept 1, unlinked 1" in report.text()
    pair = w.pair()
    assert (pair["generation"], pair["frozen"]) == (2, 0) and pair["pair_key"] != key
    states = {ln["a_fact"]: ln["state"] for ln in w.links()}
    assert states == {a1: "active", a2: "unlinked"}
    assert not [q for q in w.questions() if q["kind"] == "rebind"]
    sent = len(w.requests)
    assert w.sync().code == "ok"
    assert kinds(w, sent) == ["add"], "the unlinked fact is a candidate again"
    assert w.text_of("inbox", b1) == TEXT_A
    assert w.rows("inbox", "SELECT COUNT(*) AS n FROM facts WHERE content = ?", (TEXT_B,))[0]["n"] == 1


def test_t_epo_07_a_receiver_restored_to_between_begin_run_and_the_writes_freezes(w):
    taken: dict = {}

    def hook(label, request):
        if label == "inbox" and request["op"] == "apply" and request["ops"][0]["kind"] == "add" and not taken:
            taken["copy"] = w.copy_of("inbox")  # after this run's begin_run, before its writes

    w.linked(TEXT_A)
    w.hooks.append(hook)
    w.linked(TEXT_B)
    w.hooks.remove(hook)
    w.restore("inbox", taken["copy"])
    before = w.receipts("inbox")
    sent = len(w.requests)
    report = w.sync()
    assert report.code == "frozen" and w.pair()["frozen_reason"] == "rolled_back"
    assert applies(w, sent) == [("src", "begin_run"), ("inbox", "begin_run")]
    assert w.receipts("inbox") == before, "nothing written"


# -- 9.3: runs ------------------------------------------------------------------------------------------------------

def test_t_run_01_a_second_run_at_once_is_busy(w):
    from holomem.bridge.orchestrator import run_lock

    w.add(TEXT_A)
    before = w.journal_path.read_bytes()
    with run_lock(w.journal_path):
        report = w.sync()
    assert report.code == "busy" and report.exit_code == 2 and w.requests == []
    assert w.journal_path.read_bytes() == before
    assert w.sync().code == "ok", "the lock is let go"


def test_t_run_02_a_forget_is_planned_before_an_add_of_its_text(w):
    a, b = w.linked()
    w.edit("src", "forget", a)
    w.add(TEXT_A)  # the same text again, approved: a packet that would bring it back
    sent = len(w.requests)
    report = w.sync()
    assert kinds(w, sent) == ["forget", "add"] and report.results["forgotten_here"] == 1
    assert w.rows("inbox", "SELECT COUNT(*) AS n FROM facts")[0]["n"] == 0
    assert [q["code"] for q in w.questions()] == ["forgotten_here"]


def test_t_run_03_a_repeat_after_success_does_nothing(w):
    w.linked()
    sent = len(w.requests)
    report = w.sync()
    assert report.code == "ok" and report.operations == 0 and "0 operations" in report.text()
    assert kinds(w, sent) == []


# -- 9.3: --dry-run --------------------------------------------------------------------------------------------------

def tree(*folders) -> dict:
    import hashlib

    found = {}
    for folder in folders:
        if folder.exists():
            for path in sorted(folder.rglob("*")):
                if path.is_file():
                    found[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return found


def assert_same_tree(before: dict, after: dict) -> None:
    """Byte for byte; a read-only open of a WAL store may leave an empty WAL and its index (mode=ro), never more."""
    assert {k: v for k, v in after.items() if k in before} == before
    extra = set(after) - set(before)
    assert all(k.endswith(("-wal", "-shm")) for k in extra), extra
    assert all(k.endswith("-shm") or after[k] == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
               for k in extra)


def test_t_dry_01_a_dry_run_of_a_pair_never_run_changes_nothing(w):
    w.add(TEXT_A)
    folders = (w.paths["src"].parent, w.journal_path.parent)
    before = tree(*folders)
    report = w.dry_run()
    assert report.code == "dry_run" and report.exit_code == 0
    assert [line.split()[0] for line in report.plan] == ["add"]
    assert_same_tree(before, tree(*folders))
    assert not w.journal_path.with_name("journal.db.lock").exists() and not w.paths["inbox"].exists()
    assert [r["op"] for _l, r in w.requests] and {r["op"] for _l, r in w.requests} <= {"export", "lookup"}


def test_t_dry_01_a_dry_run_mid_life_changes_nothing_and_takes_no_lock(w):
    from holomem.bridge.orchestrator import run_lock

    a, b = w.linked()
    other = w.add(TEXT_CYR)
    w.sync()
    w.edit("src", "change", a, TEXT_B, approve=True)
    w.edit("src", "forget", other)
    w.add(TEXT_C)
    folders = (w.paths["src"].parent, w.paths["inbox"].parent)
    before = tree(*folders)
    sent = len(w.requests)
    with run_lock(w.journal_path):  # a run holds the pair: a dry run neither waits nor takes the lock
        report = w.dry_run()
    assert sorted(line.split()[0] for line in report.plan) == ["add", "change", "forget"]
    assert_same_tree(before, tree(*folders))
    assert {r["op"] for _l, r in w.requests[sent:]} <= {"export", "lookup"}


def test_t_priv_03_dry_run_output_is_kinds_addresses_and_codes(w):
    a, b = w.linked()
    w.edit("inbox", "correct", b, LOCAL)
    w.edit("src", "change", a, TEXT_B, approve=True)
    w.add(TEXT_CYR)
    w.add(TEXT_C, approve=False)
    text = w.dry_run().text()
    import re

    for line in text.splitlines():
        assert re.fullmatch(r"[ a-z0-9_:@>(),.'-]*", line), line  # no capital letter, no Cyrillic: no fact text
    assert "question two_edits" in text and "add " in text
    assert_absent(text.encode("utf-8"))


# -- 3.1: identity --------------------------------------------------------------------------------------------------

def test_t_id_02_two_ends_that_are_copies_of_one_file_are_refused(home, logs):
    import shutil

    from holomem.bridge_store import identify

    w = World(home)
    with w.store("src") as s:
        identify(s, "elsewhere")  # the file was in the bridge before it was copied
    w.paths["inbox"].parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(w.paths["src"], w.paths["inbox"])
    w.add(TEXT_A)
    report = w.sync()
    assert report.code == "same_store" and report.exit_code == 2
    assert {r["op"] for _l, r in w.requests} <= {"identify"}, "nothing but identify"
    assert all(s["base_id"] is None for s in _stores(w)), "nothing bound"
    for label in ("src", "inbox"):
        keys = {r["key"] for r in w.rows(label, "SELECT key FROM meta")}
        assert not {k for k in keys if k.startswith(("bridge_role:p1", "bridge_epoch:p1"))}
        assert w.receipts(label) == []
    w.assert_clean(logs.text.encode("utf-8"))


def _stores(w) -> list[dict]:
    with w.journal() as j:
        return j.stores()


def test_t_id_03_the_same_number_in_two_sources_is_two_facts(home, logs):
    w = World(home, two_sources=True)
    for label in ("src", "src2"):  # ten facts nobody approved, then the twelfth, in each source
        for n in range(11):
            w.add(f"Filler {n}: nothing to send.", label, approve=False)
    assert w.add(TEXT_A, "src") == 12
    w.sync()
    assert w.add(TEXT_B, "src2") == 12  # the next run: src's #12 is linked, src2's is not
    w.sync()
    links = w.links()
    assert len(links) == 2 and len({ln["a"] for ln in links}) == 2 and {ln["a_fact"] for ln in links} == {12}
    assert len({ln["last_op_b"] for ln in links}) == 2
    adds = [r for r in w.receipts("inbox") if r["kind"] == "add"]
    assert len(adds) == 2 and len({r["src_base"] for r in adds}) == 2
    assert {w.text_of("inbox", ln["b_fact"]) for ln in links} == {TEXT_A, TEXT_B}
    w.assert_clean(logs.text.encode("utf-8"))


def test_t_id_05_another_file_at_the_receivers_path_freezes_the_pair_and_is_not_written(w):
    w.linked()
    w.replace("inbox")
    data = w.paths["inbox"].read_bytes()
    report = w.sync()
    assert report.code == "frozen" and (w.pair()["frozen_reason"], w.pair()["frozen_store"]) == ("wrong_store",
                                                                                                    "inbox")
    assert w.paths["inbox"].read_bytes() == data
    assert [r["op"] for label, r in w.requests[-2:] if label == "inbox"] == ["lookup"]
    keys = {r["key"] for r in w.rows("inbox", "SELECT key FROM meta")}
    assert "bridge_store_id" not in keys, "never identified, never written"


# -- 6.3 c, 14: an exception inside the endpoint ---------------------------------------------------------------------

def test_t_wire_06c_an_exception_with_text_inside_apply_leaves_no_text_anywhere(w, monkeypatch):
    from holomem import bridge_store

    def broken(self, op):
        raise RuntimeError(f"boom {op['revision']['content']}")

    w.add(TEXT_A)
    with monkeypatch.context() as m:
        m.setattr(bridge_store.Receiver, "_add", broken)
        report = w.sync()
    assert report.code == "internal_error" and "unknown outcome: 1" in w.status()
    w.dry_run()
    assert w.sync().code == "ok" and w.link()["state"] == "active"


# -- end to end: the real endpoint process, through transport.Local (6.2) ---------------------------------------------

def test_e2e_a_pair_runs_through_the_endpoint_processes(w):
    """The source's endpoint as configured, the inbox's through holomem's own launcher with this interpreter (6.2):
    an add, a repeat that does nothing, a forget delivered; Cyrillic text crosses the pipe as bytes."""
    a = w.add(TEXT_CYR)
    report = w.sync(call=None)
    assert report.code == "ok" and report.kinds == {"add": 1}, report.text()
    b = w.link()["b_fact"]
    assert w.text_of("inbox", b) == TEXT_CYR
    report = w.sync(call=None)
    assert report.code == "ok" and report.operations == 0
    w.edit("src", "forget", a)
    report = w.sync(call=None)
    assert report.kinds == {"forget": 1} and report.results == {"forgotten": 1}
    assert w.head("inbox", b)["status"] == "forgotten" and w.link()["state"] == "forgotten"


def test_e2e_the_cli_runs_dry_run_sync_and_status(w):
    import os
    import subprocess
    import sys

    from test_bridge_f1_store import ROOT

    w.add(TEXT_A)

    def cli(*args) -> tuple[int, bytes]:
        done = subprocess.run([sys.executable, "-m", "holomem", "bridge", *args], capture_output=True, timeout=300,
                              cwd=str(ROOT), env=os.environ.copy(), stdin=subprocess.DEVNULL)
        w.reports.append(done.stdout.decode("utf-8") + done.stderr.decode("utf-8", "replace"))
        return done.returncode, done.stdout

    code, out = cli("sync", "p1", "--dry-run")
    assert code == 0 and b"plan:" in out and b"  add " in out
    assert not w.paths["inbox"].exists()
    code, out = cli("sync", "p1")
    assert code == 0 and b"1 operations (add 1)" in out
    code, out = cli("status", "p1")
    assert code == 0 and b"links: active 1" in out and b"frozen: no" in out
    code, out = cli("status", "nope")
    assert code == 2 and out == b"pair nope: no_pair\n"


# -- 9.1: the pair's configuration ----------------------------------------------------------------------------------

def test_a_pair_is_made_with_a_key_and_holomems_launcher_needs_no_path(home):
    import sys

    from holomem.bridge.orchestrator import PairError, _endpoint, create_pair

    good = [{"label": "s", "side": "hermes", "role": "source", "path": str(home / "s.db"),
             "endpoint": {"local": ["hermes-endpoint", "--db", str(home / "s.db")]}},
            {"label": "r", "side": "holomem", "role": "receiver"}]  # its path: the pair's inbox (3.3)
    for stores, directions, code in (
            (good, ["holomem->hermes"], "bad_directions"),       # no holomem source, no hermes receiver
            (good, ["hermes->hermes"], "bad_directions"),
            ([{**good[0], "endpoint": None}, good[1]], ["hermes->holomem"], "endpoint_required"),
            ([good[0], {**good[1], "label": "s"}], ["hermes->holomem"], "bad_store_labels")):
        with pytest.raises(PairError) as refused:
            create_pair("q1", stores, directions)
        assert refused.value.code == code
    path = create_pair("q1", good, ["hermes->holomem"])
    with pytest.raises(PairError):
        create_pair("q1", good, ["hermes->holomem"])
    from holomem.bridge.journal import Journal

    with Journal(path, readonly=True) as j:
        pair, stores = j.pair(), {s["label"]: s for s in j.stores()}
    assert pair["generation"] == 1 and len(bytes.fromhex(pair["pair_key"])) == 32 and not pair["frozen"]
    inbox = str((home / "home" / "bridge" / "q1" / "inbox.db").resolve())
    assert stores["r"]["path"] == inbox
    assert _endpoint(stores["r"]).argv == (sys.executable, "-m", "holomem", "bridge", "endpoint", "--db", inbox)
    assert _endpoint(stores["s"]).argv == ("hermes-endpoint", "--db", str(home / "s.db"))
