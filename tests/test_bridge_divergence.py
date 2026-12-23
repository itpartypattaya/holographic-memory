"""The two sides of a pair never differ in silence (review of 2026-12-23): a run either brings the copy to where the source
is or asks the owner, and a rebind neither drops a link because a store did not answer nor deletes a fact by itself."""
from __future__ import annotations

import pytest
from bridge_world import TEXT_A, TEXT_B, TEXT_C, World


@pytest.fixture
def w(tmp_path, monkeypatch):
    from test_bridge_f1_store import ROOT

    monkeypatch.setenv("HOLOMEM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    world = World(tmp_path)
    yield world
    world.assert_clean()  # no text of a fact in the journal, the requests' ids or the reports


def history(w, *texts):
    a, b = w.linked(TEXT_A)
    for text in texts:
        w.edit("src", "change", a, text, approve=True)
        assert w.sync().code == "ok"
    return a, b


@pytest.mark.parametrize("steps", [1, 2])
def test_a_revert_reaches_the_copy_however_deep_it_is(w, steps):
    a, b = history(w, TEXT_B, TEXT_C)
    for _ in range(steps):
        w.edit("src", "revert", a)
    w.sync()
    assert w.text_of("inbox", b) == w.text_of("src", a) == (TEXT_B if steps == 1 else TEXT_A)
    sent = len(w.ops_sent())
    assert w.sync().code == "ok" and len(w.ops_sent()) == sent  # and then there is nothing more to send


@pytest.mark.parametrize("lose", [None, "revert", "resume"])
def test_a_revert_past_an_end_leaves_the_copy_current_like_the_source(w, lose):
    """Ended, resumed with another text, and both undone: one revert of the copy gives the ended version back."""
    a, b = w.linked(TEXT_A)
    w.edit("src", "end", a, approve=True)
    w.sync()
    w.edit("src", "resume", a, TEXT_B, approve=True)
    assert w.sync().code == "ok" and w.text_of("inbox", b) == TEXT_B
    for _ in range(2):
        w.edit("src", "revert", a)
    if lose:
        w.lose(lose)
        w.sync()
        w.hooks.clear()
    w.sync()
    w.sync()
    assert w.text_of("src", a) == w.text_of("inbox", b) == TEXT_A
    sent = len(w.ops_sent())
    assert w.sync().code == "ok" and len(w.ops_sent()) == sent


def test_a_deep_revert_does_not_write_over_an_edit_of_the_receiver(w):
    a, b = history(w, TEXT_B, TEXT_C)
    for _ in range(2):
        w.edit("src", "revert", a)
    w.edit("inbox", "change", b, "Marker 9z9z: the test router was given away.")
    w.sync()
    assert w.text_of("inbox", b).startswith("Marker 9z9z") and [q["kind"] for q in w.questions()] == ["two_edits"]


@pytest.mark.parametrize("ended, choice, status", [("inbox", "take-source", "current"), ("inbox", "keep-mine", "ended"),
                                                   ("src", "take-source", "ended"), ("src", "keep-mine", "current")])
def test_the_same_text_ended_on_one_side_only_is_a_question(w, ended, choice, status):
    a, b = w.linked(TEXT_A)
    w.edit("src", "change", a, TEXT_B, approve=True)
    w.edit("inbox", "change", b, TEXT_B)
    w.edit(ended, "end", {"src": a, "inbox": b}[ended], approve=ended == "src")
    w.sync()
    (q,) = w.questions()
    assert q["kind"] == "two_edits"
    w.orch().answer(q["question_id"], choice)
    assert w.sync().code == "ok"
    (last,) = w.rows("inbox", "SELECT content, status FROM fact_versions WHERE fact_id = ? ORDER BY version_id DESC "
                              "LIMIT 1", (b,))
    assert (last["content"], last["status"]) == (TEXT_B, status)
    assert w.sync().code == "ok" and w.questions() == []


def freeze(w):
    """A pair that has to be bound again: its inbox came back from a copy made before the last run."""
    a, b = w.linked(TEXT_A)
    copy = w.copy_of("inbox")
    w.sync()
    w.restore("inbox", copy)
    return a, b


@pytest.mark.parametrize("op", ["export", "lookup"])
def test_a_store_that_does_not_answer_during_a_rebind_unlinks_nothing(w, op):
    a, b = freeze(w)
    assert w.sync().code == "frozen"
    w.hooks.append(lambda label, req: "drop" if req["op"] == op and req["generation"] > 1 else None)
    assert w.orch().rebind().code != "ok"
    assert [ln["state"] for ln in w.links()] == ["active"]
    w.hooks.clear()
    report = w.orch().rebind()
    assert report.code == "ok" and "links kept 1, unlinked 0" in report.text()
    w.edit("src", "change", a, TEXT_B, approve=True)
    assert w.sync().code == "ok" and w.text_of("inbox", b) == TEXT_B


@pytest.mark.parametrize("where, other", [("inbox", "src"), ("src", "inbox")])
def test_a_forget_from_before_a_rebind_is_the_owners_question(w, where, other):
    """docs/bridge.md 10.4: no forget is carried across a re-bind on its own. Nor is it lost: the owner is asked."""
    a, b = freeze(w)
    ids = {"src": a, "inbox": b}
    w.edit(where, "forget", ids[where])
    assert w.sync().code == "frozen" and w.orch().rebind().code == "ok"
    w.sync()
    assert w.text_of(other, ids[other]) == TEXT_A
    (q,) = w.questions()
    assert q["kind"] == "forget_unconfirmed"
    w.orch().answer(q["question_id"], "forget-there")
    w.sync()
    assert w.text_of(other, ids[other]) is None


@pytest.mark.parametrize("where, other", [("inbox", "src"), ("src", "inbox")])
def test_a_forget_made_after_a_rebind_is_carried_as_ever(w, where, other):
    a, b = freeze(w)
    ids = {"src": a, "inbox": b}
    assert w.sync().code == "frozen" and w.orch().rebind().code == "ok"
    assert w.sync().code == "ok"
    w.edit(where, "forget", ids[where])
    w.sync()
    assert w.text_of(other, ids[other]) is None and w.questions() == []


def test_an_old_secret_is_not_sent_however_it_was_approved(w):
    """The receiver's screen refuses it after it has been handed over; the sender's screen is the one that protects."""
    with w.store("src") as s:
        fid = s.add_fact("The NAS password: Zx9abcd77qq")
        w.approve(s, fid)
    sent = []
    w.hooks.append(lambda label, req: sent.append(str(req)) and None)
    w.sync()
    assert not any("Zx9abcd77qq" in request for request in sent)
    assert "Zx9abcd77qq" not in str(w.dry_run().text()) and "screened" in w.dry_run().text()


def test_a_rebind_keeps_the_link_of_a_fact_the_screen_would_refuse_today(w, monkeypatch):
    """Sent before the screen knew it: the copy is there, so its forget must still reach it."""
    from holomem import bridge_store

    a, b = freeze(w)
    assert w.sync().code == "frozen"
    monkeypatch.setattr(bridge_store, "_holds_a_secret", lambda rev: True)
    assert "links kept 1, unlinked 0" in w.orch().rebind().text()
    w.sync()
    w.edit("src", "forget", a)
    w.sync()
    assert w.text_of("inbox", b) is None
