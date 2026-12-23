"""What the reading tools say about a fact: what the agent uses, not the search's own bookkeeping.

Every row enters the context of the conversation, so it holds only what the agent acts on (2026-12-23):
- the id, the text, the category, the trust and the origin; "match" when it was found by meaning, "confirmations" when
  the person confirmed it;
- the keywords, when the fact has any: memory_update replaces them and memory_change drops them, so the agent must see
  the old ones to give them again;
- the day it was last written, in the store's timezone (a fact written at 03:00 at UTC+7 is not from yesterday);
- not the counters, the ranks and scores (the order says it), nor the times of day; no empty field.
A search as_of a day keeps what the question is about: the version, its dates and its status. memory_review and
memory_contradict name their reasons and are not cut.
"""
from __future__ import annotations

import datetime

import pytest

from holomem.config import Config
from holomem.memory import Context, open_memory
from holomem.tools import Tools

ROW = {"fact_id", "content", "category", "trust_score", "origin", "updated_at"}


@pytest.fixture
def tools(tmp_path):
    ctx = Context(client="test", cwd=str(tmp_path))
    memory = open_memory(Config(home=tmp_path, db_path=tmp_path / "memory_store.db"), ctx)
    memory.store.tz = datetime.timezone(datetime.timedelta(hours=7))
    yield Tools(memory, ctx)
    memory.close()


def ask(tools, name, **args):
    answer, is_error = tools.call(name, args)
    assert not is_error, answer
    return answer


def two_facts(tools) -> tuple[int, int]:
    ids = (ask(tools, "memory_add", content="Mark rides a blue Vespa scooter", entities=["Mark"], origin="said",
               keywords=["motorbike", "commute"])["fact_id"],
           ask(tools, "memory_add", content="Mark keeps the Vespa keys in the hall", entities=["Mark"],
               origin="inferred")["fact_id"])
    # written at 20:30 UTC, which is the next morning at UTC+7
    tools.store._write("UPDATE facts SET created_at = '2026-10-30 20:30:00', updated_at = '2026-10-31 20:30:00'")
    return ids


READS = [("memory_search", {"query": "Mark Vespa"}), ("memory_probe", {"entity": "Mark"}),
         ("memory_related", {"entity": "Mark"}), ("memory_reason", {"entities": ["Mark"]}), ("memory_list", {})]


@pytest.mark.parametrize("name, args", READS)
def test_a_row_holds_what_the_agent_uses_and_no_more(tools, name, args):
    with_keywords, without = two_facts(tools)
    rows = {r["fact_id"]: r for r in ask(tools, name, **args)["results"]}
    assert set(rows[without]) == ROW
    assert set(rows[with_keywords]) == ROW | {"tags"}
    row = rows[with_keywords]
    assert row["content"] == "Mark rides a blue Vespa scooter" and row["origin"] == "said"
    assert "motorbike" in row["tags"] and "commute" in row["tags"]
    assert row["updated_at"] == "2026-11-01" and isinstance(row["trust_score"], float)


def test_a_search_as_of_a_day_keeps_the_version_and_its_dates(tools):
    fact, _ = two_facts(tools)
    ask(tools, "memory_change", fact_id=fact, content="Mark rides a red Vespa scooter")
    found = ask(tools, "memory_search", query="Mark Vespa scooter", as_of="today")
    row = next(r for r in found["results"] if r["fact_id"] == fact)
    assert row["content"] == "Mark rides a red Vespa scooter" and row["version"] == 2 and row["status"] == "current"
    assert "valid_from" in row and "valid_to" in row and "score" not in row
    before = ask(tools, "memory_search", query="Mark Vespa scooter", as_of="2026-01-01")
    assert before["undetermined"] and all("score" not in r and r["reason"] for r in before["undetermined"])


def test_a_confirmed_fact_says_so(tools):
    fact, _ = two_facts(tools)
    ask(tools, "memory_feedback", fact_id=fact, action="confirmed")
    row = next(r for r in ask(tools, "memory_search", query="scooter")["results"] if r["fact_id"] == fact)
    assert row["confirmations"] == 1


def test_the_keywords_a_row_shows_are_enough_to_keep_them_in_an_update(tools):
    fact, _ = two_facts(tools)
    row = next(r for r in ask(tools, "memory_search", query="scooter")["results"] if r["fact_id"] == fact)
    shown = row["tags"].removeprefix("keywords: ").split(", ")
    ask(tools, "memory_update", fact_id=fact, keywords=shown + ["moped"])
    for word in ("motorbike", "commute", "moped"):
        assert fact in [r["fact_id"] for r in ask(tools, "memory_search", query=word)["results"]], word
