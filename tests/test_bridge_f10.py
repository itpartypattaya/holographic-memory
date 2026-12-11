"""Revision 5 of the fact bridge `bridge/1` on the PC (docs/bridge.md 5.1, 5.2; phase F10: the PC sends to Hermes).

Requirements, in the owner's words (Anton, 10.12 and 12.12.2026):
- "at the bridge the agent picks the facts itself": the session that runs the dream sees every waiting fact at once
  (up to 50, each with its topic), keeps back the technical and unimportant ones on its own, and puts one question
  about the rest to the person. Keeping back never sends or moves anything; only the person approves (T-APR-11);
- what the agent kept back stays kept back even when the person answers "all" (the answer names it
  `already_decided`), and the person can take it back (`undo`);
- "never such" in a batch of several topics names the topic;
- with both directions set up (`<pair>-in` moving the agent's facts into the main store, `<pair>-out` sending from
  it), a fact that came from the agent is never offered to be sent back to it.
"""
from __future__ import annotations

import json
import sys

import pytest

from bridge_world import PAIR, TEXT_A, TEXT_C, TEXT_K, World, assert_absent
from test_bridge_approvals import ALL_TEXTS, ALPHA, BETA, NAME_ONE, NAME_TWO, Pc, _later, cli, home  # noqa: F401

pytest.importorskip("numpy")

MANY = [f"Note {i:02d} of the gamma set: bin {i} holds part {i * 7}." for i in range(1, 61)]


@pytest.fixture
def pc(home):  # noqa: F811
    world = Pc(home)
    yield world
    for blob in world.outputs:
        assert_absent(blob.encode("utf-8"), (*ALL_TEXTS, *MANY))


def _exclude(batch_id: str, *numbers: int) -> dict:
    from holomem.bridge import approvals

    return approvals.exclude(PAIR, batch_id, numbers)


def _received(pc: Pc) -> list[str]:
    return [r["content"] for r in pc.rows("SELECT content FROM facts ORDER BY fact_id", path=pc.recv)]


# -- show: one batch of every waiting fact --------------------------------------------------------------------------

def test_one_show_offers_every_waiting_fact_at_once_each_with_its_topic(pc):
    for t in MANY[:30]:
        pc.add(t, category="work")
    for t in ALPHA[:6]:
        pc.add(t, names=[NAME_ONE])
    for t in BETA:
        pc.add(t, names=[NAME_TWO])
    shown = pc.show()
    assert len(shown["facts"]) == 40 and shown["waiting_after"] == 0
    assert [f["n"] for f in shown["facts"]] == list(range(1, 41))
    topics = [(f["topic"]["kind"], f["topic"]["name"]) for f in shown["facts"]]
    assert topics == [("category", "work")] * 30 + [("entity", NAME_ONE)] * 6 + [("entity", NAME_TWO)] * 4
    assert pc.candidates()["send"]["batches"][0]["items"].__len__() == 10, "the dream's queue keeps batches of 10"
    assert "exclude" in shown["keep_back_with"] and shown["batch_id"] in shown["keep_back_with"]


def test_a_long_queue_is_offered_fifty_at_a_time(pc):
    for t in MANY:
        pc.add(t)
    first = pc.show()
    assert len(first["facts"]) == 50 and first["waiting_after"] == 10
    pc.resolve(first["batch_id"], "none")
    assert len(pc.show()["facts"]) == 10


# -- exclude: the agent keeps back, the owner answers once ----------------------------------------------------------

def test_the_agent_keeps_facts_back_and_the_owners_all_sends_only_the_rest(pc):
    ids = [pc.add(t, names=[NAME_ONE]) for t in ALPHA[:5]]
    shown = pc.show()
    kept = _exclude(shown["batch_id"], 2, 4)
    pc.outputs.append(json.dumps(kept))
    assert (kept["excluded"], kept["left"]) == ([2, 4], [1, 3, 5])
    assert [(r["fact_id"], r["decision"], r["decided_by"]) for r in pc.approvals()] == [
        (ids[1], "exclude", "agent"), (ids[3], "exclude", "agent")], "keeping back writes no send"
    assert pc.sync().results.get("added") is None, "nothing goes before the owner's answer"
    done = pc.resolve(shown["batch_id"], "all")
    assert (done["approved"], done["already_decided"], done["excluded"]) == ([1, 3, 5], [2, 4], [])
    report = pc.sync()
    assert report.code == "ok" and report.results.get("added") == 3
    assert _received(pc) == [ALPHA[0], ALPHA[2], ALPHA[4]]
    assert pc.candidates()["send"]["pending"] == 0, "what the agent kept back is not asked again"


def test_exclude_refuses_numbers_the_batch_does_not_have_and_a_batch_that_is_not_open(pc):
    from holomem.bridge.approvals import Refusal

    pc.add(ALPHA[0], names=[NAME_ONE])
    pc.add(ALPHA[1], names=[NAME_ONE])
    shown = pc.show()
    for bad in ((), (3,), (1, 9)):
        with pytest.raises(Refusal) as refused:
            _exclude(shown["batch_id"], *bad)
        assert refused.value.code == "bad_request"
    with pytest.raises(Refusal) as refused:
        _exclude("f" * 32, 1)
    assert refused.value.code == "unknown_batch"
    pc.resolve(shown["batch_id"], "all")
    with pytest.raises(Refusal) as refused:
        _exclude(shown["batch_id"], 1)
    assert refused.value.code == "resolved"
    assert [r["decision"] for r in pc.approvals()] == ["send", "send"]


def test_a_fact_changed_after_showing_is_not_kept_back(pc):
    one = pc.add(TEXT_A, names=[NAME_ONE])
    pc.add(TEXT_C, names=[NAME_ONE])
    shown = pc.show()
    pc.store(lambda s: s.change_fact(one, ALPHA[0]))
    kept = _exclude(shown["batch_id"], 1, 2)
    assert (kept["excluded"], kept["changed_since_approval"], kept["left"]) == ([2], [1], [1])


def test_the_owner_takes_back_what_the_agent_kept_back(pc):
    for t in ALPHA[:3]:
        pc.add(t, names=[NAME_ONE])
    shown = pc.show()
    _exclude(shown["batch_id"], 1, 2)
    from holomem.bridge import approvals

    lifted = approvals.undo(PAIR, shown["batch_id"])
    assert (lifted["excluded_lifted"], lifted["rules_lifted"]) == (2, 0)
    done = pc.resolve(shown["batch_id"], "all")
    assert (done["approved"], done["already_decided"]) == ([1, 2, 3], [])


def test_undo_after_the_answer_lets_the_kept_facts_wait_again(pc):
    from holomem.bridge import approvals

    for t in ALPHA[:3]:
        pc.add(t, names=[NAME_ONE])
    shown = pc.show()
    _exclude(shown["batch_id"], 3)
    pc.resolve(shown["batch_id"], "none")
    assert pc.candidates()["send"]["pending"] == 0
    approvals.undo(PAIR, shown["batch_id"])
    again = pc.show()
    assert [f["text"] for f in again["facts"]] == ALPHA[:3]


def test_the_agent_cannot_keep_back_a_fact_the_pair_already_sent(pc):
    # Fable review 12.12: an exclusion is of the whole fact — on a fact already sent it would freeze the other side's
    # copy at its old revision (no change, no end ever goes) without the owner's word
    one = pc.add(TEXT_A, names=[NAME_ONE])
    pc.add(TEXT_C, names=[NAME_ONE])
    first = pc.show()
    pc.resolve(first["batch_id"], "all_but", but=[2])
    assert pc.sync().results.get("added") == 1
    pc.store(lambda s: s.change_fact(one, ALPHA[0]))  # the owner edits the sent fact: a new revision waits
    again = pc.show()
    assert [f["text"] for f in again["facts"]] == [ALPHA[0]]
    kept = _exclude(again["batch_id"], 1)
    assert (kept["already_sent"], kept["excluded"], kept["left"]) == ([1], [], [1])
    assert [r["decided_by"] for r in pc.approvals() if r["decision"] == "exclude"] == ["local"], "only the owner's"
    pc.resolve(again["batch_id"], "all")
    assert pc.sync().code == "ok" and _received(pc) == [ALPHA[0]], "the change reaches the other side"


def test_undo_with_numbers_takes_back_only_those(pc):
    from holomem.bridge import approvals
    from holomem.bridge.approvals import Refusal

    for t in ALPHA[:4]:
        pc.add(t, names=[NAME_ONE])
    shown = pc.show()
    _exclude(shown["batch_id"], 1, 2, 3)
    with pytest.raises(Refusal):
        approvals.undo(PAIR, shown["batch_id"], [9])
    assert approvals.undo(PAIR, shown["batch_id"], [2])["excluded_lifted"] == 1
    done = pc.resolve(shown["batch_id"], "all")
    assert (done["approved"], done["already_decided"]) == ([2, 4], [1, 3]), "the others stay kept back"


def test_never_such_in_a_mixed_batch_names_the_topic(pc):
    from holomem.bridge.approvals import Refusal

    for t in ALPHA[:2]:
        pc.add(t, names=[NAME_ONE])
    for t in BETA[:2]:
        pc.add(t, category="work")
    shown = pc.show()
    with pytest.raises(Refusal):  # several topics, none named
        pc.resolve(shown["batch_id"], "never", never="entity")
    with pytest.raises(Refusal):  # a name no fact of the batch has
        pc.resolve(shown["batch_id"], "never", never="entity", value="Nowhere Annex")
    done = pc.resolve(shown["batch_id"], "never", never="category", value="work")
    assert done["rule"] == {"kind": "exclude_category", "value": "work"}
    assert pc.candidates()["send"]["pending"] == 2, "the named topic stops waiting, the other still waits"


def test_exclude_and_undo_from_the_command_line(pc):
    pc.add(ALPHA[0], names=[NAME_ONE])
    pc.add(ALPHA[1], names=[NAME_ONE])
    shown = json.loads(cli("show", PAIR)[1])
    code, out, err = cli("exclude", PAIR, shown["batch_id"], "2")
    assert (code, err) == (0, b"") and json.loads(out)["left"] == [1]
    assert_absent(out, ALL_TEXTS)
    code, out, _ = cli("undo", PAIR, shown["batch_id"])
    assert code == 0 and json.loads(out)["excluded_lifted"] == 1
    assert cli("exclude", PAIR, shown["batch_id"], "7")[:2] == (2, b"pair p1: bad_request\n")
    code, out, _ = cli("resolve", PAIR, shown["batch_id"], "never", "Category", "general")
    assert code == 0 and json.loads(out)["rule"]["value"] == "general"


# -- both directions: nothing goes back where it came from ----------------------------------------------------------

def test_a_fact_moved_in_from_the_agent_is_never_offered_to_send_back(home):  # noqa: F811
    from holomem.bridge import approvals
    from holomem.bridge.orchestrator import create_pair

    w = World(home, main=True)
    with w.store("main") as s:
        s.add_fact(TEXT_K)  # the PC's own fact
    w.linked(TEXT_A)
    shown = approvals.show(PAIR, "move", now=_later(8))
    approvals.resolve(PAIR, shown["batch_id"], "all")
    assert w.sync().code == "ok"
    assert [r["content"] for r in w.rows("main", "SELECT content FROM facts ORDER BY fact_id")] == [TEXT_K, TEXT_A]
    out = home / "hermes-out" / "received.db"
    create_pair("p1-out", [{"label": "global", "side": "holomem", "role": "source", "path": str(w.paths["main"])},
                           {"label": "received", "side": "hermes", "role": "receiver", "path": str(out),
                            "endpoint": {"local": [sys.executable, "-m", "holomem", "bridge", "endpoint", "--db",
                                                   str(out)]}}], ["holomem->hermes"])
    from holomem.bridge.orchestrator import Orchestrator

    text = Orchestrator("p1-out", call=w.call).dry_run().text()  # the setup's step 4 on the second pair of "both"
    assert "wrong_store" not in text and text.count("store global: not identified by this pair yet") == 1, text
    offered = approvals.show("p1-out", "send")
    assert [f["text"] for f in offered["facts"]] == [TEXT_K]
    assert approvals.candidates("p1-out")["send"]["pending"] == 1, "only the PC's own fact waits"
