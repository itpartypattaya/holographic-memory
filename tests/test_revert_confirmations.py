"""What a person confirmed is a text. A revert brings another text back, and it is not the one they confirmed (review of
2026-12-23): an agent's guess came back marked as confirmed by the person."""
from __future__ import annotations

import pytest

from holomem import config
from holomem.memory import Context, Memory
from holomem.tools import Tools

LONDON, BERLIN = "Alice lives in London near the river.", "Alice lives in Berlin near the river."


@pytest.fixture
def call(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLOMEM_HOME", str(tmp_path / "home"))
    memory = Memory(config.load(), tmp_path / "m.db")
    tools = Tools(memory, Context("claude-code", "s", str(tmp_path)))

    def call(name, **args):
        result, refused = tools.call(f"memory_{name}", args)
        assert not refused, result
        return result
    call.store = memory.store
    yield call
    memory.close()


def fact(call):
    (found,) = call("search", query="Alice lives river")["results"]
    return found


@pytest.mark.parametrize("how", ["change", "correct"])
def test_a_reverted_guess_is_a_guess_again(call, how):
    fid = call("add", content=LONDON, origin="inferred")["fact_id"]
    start = fact(call)["trust_score"]
    call(how, fact_id=fid, content=BERLIN, origin="said")
    call("feedback", fact_id=fid, action="confirmed")
    call("feedback", fact_id=fid, action="helpful")
    call("revert", fact_id=fid)
    now = fact(call)
    assert now["content"] == LONDON and now["origin"] == "inferred"
    helpful = call.store.read("SELECT helpful_count FROM facts WHERE fact_id = ?", (fid,))[0][0]  # no tool shows it
    assert not now.get("confirmations") and helpful == 0 and now["trust_score"] == start


def test_an_undone_end_keeps_what_the_person_confirmed(call):
    """The same text holds again: it is the one they confirmed."""
    fid = call("add", content=LONDON, origin="inferred")["fact_id"]
    call("feedback", fact_id=fid, action="confirmed")
    call("end", fact_id=fid)
    call("revert", fact_id=fid)
    assert fact(call)["origin"] == "confirmed" and fact(call)["confirmations"] == 1


def test_a_reverted_date_keeps_what_the_person_confirmed(call):
    """Only the start was corrected and put back; the claim never changed."""
    fid = call("add", content=LONDON, origin="inferred", valid_from="2026-01-10")["fact_id"]
    call("feedback", fact_id=fid, action="confirmed")
    call("correct", fact_id=fid, valid_from="2026-01-05")
    call("revert", fact_id=fid)
    assert fact(call)["origin"] == "confirmed"


def test_an_undone_resume_with_another_text_leaves_no_confirmation_behind(call):
    fid = call("add", content=LONDON, origin="inferred")["fact_id"]
    call("end", fact_id=fid)
    call("change", fact_id=fid, content=BERLIN, origin="said")  # it holds again, with another text
    call("feedback", fact_id=fid, action="confirmed")
    call("revert", fact_id=fid)  # ended again, as London
    call("revert", fact_id=fid)  # and London holds again
    assert fact(call)["content"] == LONDON and fact(call)["origin"] == "inferred"
