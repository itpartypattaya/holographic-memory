"""`expect` and an end another session wrote (ported from hermes-plugin-holographic 0.45.0, 2026-12-10).

memory_end closes the current version in place: the fact's head keeps its version id. So an agent that read a fact
while it held and passed that id to memory_change after another session ended it brought the ended fact back without
a word (`resumed`); memory_revert took no `expect` at all and undid the end too.

Requirements, in the user's words:
- memory_revert takes `expect` like every other write: a fact that changed since it was read is not reverted;
- with `expect`, memory_change or memory_revert of a fact that has ended brings it back only when the agent says
  so with `resume: true` (it read the fact as ended, and the person said it holds again); otherwise nothing is
  written and the answer says the fact has ended and how to bring it back;
- the agent that read the fact as ended passes `resume: true` with the same `expect`, and the write goes as before;
- without `expect` nothing changes: memory_change of an ended fact resumes it.
"""
from __future__ import annotations

import pytest

from test_mcp_server import Client


@pytest.fixture
def mcp(tmp_path) -> Client:
    client = Client(tmp_path / "holo").start()
    yield client
    client.close()


def add(mcp, content: str) -> int:
    answer, is_error = mcp.call("memory_add", content=content, origin="said", valid_from="2026-01-05")
    assert not is_error and answer["status"] == "added", answer
    return answer["fact_id"]


def versions(mcp, fact_id: int) -> list[tuple]:
    return [(v["version_id"], v["status"], v["content"])
            for v in mcp.call("memory_history", fact_id=fact_id)[0]["versions"]]


def head(mcp, fact_id: int) -> int:
    return [v for v in mcp.call("memory_history", fact_id=fact_id)[0]["versions"]
            if v["status"] != "corrected"][-1]["version_id"]


def read_then_ended(mcp) -> tuple[int, int]:
    """A fact one session read while it held (fact_id, the version id it saw); another session then ended it."""
    fact_id = add(mcp, "Mark owns the release checklist")
    seen = head(mcp, fact_id)
    ended, is_error = mcp.call("memory_end", fact_id=fact_id, valid_to="2026-02-01")
    assert not is_error and ended["status"] == "ended", ended
    return fact_id, seen


def test_a_change_from_a_session_that_read_it_holding_does_not_bring_it_back(mcp):
    fact_id, seen = read_then_ended(mcp)
    before = versions(mcp, fact_id)
    answer, is_error = mcp.call("memory_change", fact_id=fact_id, content="Lena owns the release checklist",
                                valid_from="2026-02-05", expect={str(fact_id): seen})
    assert is_error and "ended" in answer["error"] and "resume" in answer["error"], answer
    assert versions(mcp, fact_id) == before


def test_a_revert_from_a_session_that_read_it_holding_does_not_undo_the_end(mcp):
    fact_id, seen = read_then_ended(mcp)
    before = versions(mcp, fact_id)
    answer, is_error = mcp.call("memory_revert", fact_id=fact_id, expect={str(fact_id): seen})
    assert is_error and "resume" in answer.get("error", ""), answer
    assert versions(mcp, fact_id) == before


def test_revert_takes_expect(mcp):
    fact_id = add(mcp, "The deadline is Friday")
    mcp.call("memory_change", fact_id=fact_id, content="The deadline is Monday", valid_from="2026-02-01")
    seen = head(mcp, fact_id)
    mcp.call("memory_change", fact_id=fact_id, content="The deadline is Tuesday", valid_from="2026-02-03")
    now = head(mcp, fact_id)
    before = versions(mcp, fact_id)
    answer, is_error = mcp.call("memory_revert", fact_id=fact_id, expect={str(fact_id): seen})
    assert is_error and answer.get("changed_since") == {str(fact_id): now}, answer
    assert versions(mcp, fact_id) == before
    answer, is_error = mcp.call("memory_revert", fact_id=fact_id, expect={str(fact_id): now})
    assert not is_error and answer["status"] == "reverted", answer


def test_resume_brings_it_back(mcp):
    fact_id, seen = read_then_ended(mcp)
    answer, is_error = mcp.call("memory_change", fact_id=fact_id, content="Lena owns the release checklist",
                                valid_from="2026-02-05", expect={str(fact_id): seen}, resume=True)
    assert not is_error and answer["status"] == "resumed", answer


def test_resume_undoes_an_end_with_revert(mcp):
    fact_id, seen = read_then_ended(mcp)
    answer, is_error = mcp.call("memory_revert", fact_id=fact_id, expect={str(fact_id): seen}, resume=True)
    assert not is_error and answer["status"] == "reverted", answer


def test_resume_does_not_pass_a_stale_version(mcp):
    fact_id, seen = read_then_ended(mcp)
    mcp.call("memory_change", fact_id=fact_id, content="Lena owns the release checklist", valid_from="2026-02-05",
             expect={str(fact_id): seen}, resume=True)
    answer, is_error = mcp.call("memory_change", fact_id=fact_id, content="Olga owns the release checklist",
                                valid_from="2026-02-07", expect={str(fact_id): seen}, resume=True)
    assert is_error and "changed_since" in answer, answer


def test_without_expect_a_change_resumes_an_ended_fact_as_before(mcp):
    fact_id, _ = read_then_ended(mcp)
    answer, is_error = mcp.call("memory_change", fact_id=fact_id, content="Lena owns the release checklist",
                                valid_from="2026-02-05")
    assert not is_error and answer["status"] == "resumed", answer


def test_a_change_of_a_fact_that_holds_needs_no_resume(mcp):
    fact_id = add(mcp, "Mark owns the release checklist")
    answer, is_error = mcp.call("memory_change", fact_id=fact_id, content="Lena owns the release checklist",
                                valid_from="2026-02-05", expect={str(fact_id): head(mcp, fact_id)})
    assert not is_error and answer["status"] == "changed", answer


def test_the_schemas_offer_it():
    from holomem.tools import SCHEMAS
    by_name = {s["name"]: s["inputSchema"]["properties"] for s in SCHEMAS}
    assert "expect" in by_name["memory_revert"]
    for name in ("memory_change", "memory_revert"):
        assert by_name[name]["resume"]["type"] == "boolean", name
