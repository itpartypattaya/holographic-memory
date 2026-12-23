"""What the tool descriptions ask of the agent that writes a fact (2026-12-23), and that the store does what they rest on.

- Keywords: among them a few short phrases for the tasks the fact is needed in, in the person's words and language ("commit
  this" for a rule about commit messages), wherever keywords are given; the limits of 12 and 40 stay said. How much it
  helps is not measured here; that such a phrase finds its fact is.
- A new text says what is true now, not how it changed: the store keeps the history. A ban, or an end still asked about, is
  a fact of its own.
"""
from __future__ import annotations

import pytest

from holomem.config import Config
from holomem.memory import Context, open_memory
from holomem.tools import SCHEMAS, Tools

BY_NAME = {s["name"]: s for s in SCHEMAS}


@pytest.fixture
def tools(tmp_path):
    ctx = Context(client="test", cwd=str(tmp_path))
    memory = open_memory(Config(home=tmp_path, db_path=tmp_path / "memory_store.db"), ctx)
    yield Tools(memory, ctx)
    memory.close()


@pytest.mark.parametrize("name", ["memory_add", "memory_change", "memory_correct", "memory_update"])
def test_keywords_ask_for_the_tasks_a_fact_is_needed_in(name):
    said = BY_NAME[name]["inputSchema"]["properties"]["keywords"]["description"]
    for part in ("2-3 short phrases", "tasks", "language", "12", "40 characters", "keywords_dropped"):
        assert part in said, part


def test_enrich_asks_for_them_too(tools):
    tools.call("memory_add", {"content": "Commit messages are written in English"})
    assert "tasks" in tools.call("memory_enrich", {})[0]["hint"]


@pytest.mark.parametrize("name", ["memory_add", "memory_change", "memory_correct"])
def test_a_new_text_says_what_is_true_now(name):
    said = BY_NAME[name]["description"]
    for part in ("true now", "not how it changed", "history", "ban"):
        assert part in said, part


def test_a_task_phrase_finds_its_fact(tools):
    rule, _ = tools.call("memory_add", {"content": "Сообщения коммитов пишутся на английском", "origin": "said",
                                        "keywords": ["закоммить это", "оформи PR"]})
    tools.call("memory_add", {"content": "Отчёты сдаются по пятницам", "origin": "said"})
    assert rule["keywords"] == ["закоммить это", "оформи PR"] and "keywords_dropped" not in rule
    for asked in ("закоммить это", "Закоммить, пожалуйста"):
        found = tools.call("memory_search", {"query": asked})[0]["results"]
        assert [r["fact_id"] for r in found] == [rule["fact_id"]], asked
