"""The repeat window after the client compacted the conversation (SessionStart with source "compact").

Requirements:
- a fact shown before a compaction may be gone from the model's context, so the next message it is relevant to brings
  it again, in Claude Code and in Codex; a session resumed, cleared or started keeps the window it had;
- another session's window is not touched;
- a state.db another process holds, for writing or altogether, neither delays the session's start past its deadline
  nor costs its block; without a state.db none is made.
"""
from __future__ import annotations

import sqlite3

import pytest

from test_hooks import context, hook, prompt, seed

FACT = "The billing service deploys to the staging server with systemd"
ASK = "How does the billing service deploy?"


@pytest.fixture
def home(tmp_path):
    return tmp_path / "holo"


def start(home, source: str, session: str = "s1", client: str = "claude-code") -> str:
    payload = {"session_id": session, "cwd": "", "hook_event_name": "SessionStart", "source": source,
               "transcript_path": "", "model": "m"}
    return context(hook(home, "session-start", payload, client), "SessionStart")


@pytest.mark.parametrize("client", ["claude-code", "codex"])
def test_a_fact_shown_before_a_compaction_comes_again_after_it(home, client):
    seed(home, [(FACT, [])])
    assert FACT in context(hook(home, "user-prompt", prompt(ASK), client))
    assert context(hook(home, "user-prompt", prompt(ASK), client)) == ""  # still in the context: not repeated
    assert "Active" in start(home, "compact", client=client)
    assert FACT in context(hook(home, "user-prompt", prompt(ASK), client))


def test_only_a_compaction_of_that_session_ends_the_window(home):
    seed(home, [(FACT, [])])
    assert FACT in context(hook(home, "user-prompt", prompt(ASK)))
    start(home, "resume")
    assert context(hook(home, "user-prompt", prompt(ASK))) == ""
    start(home, "compact", session="s2")
    assert context(hook(home, "user-prompt", prompt(ASK))) == ""


@pytest.mark.parametrize("lock", ["IMMEDIATE", "EXCLUSIVE"])
def test_a_held_state_db_does_not_cost_the_session_its_block(home, lock):
    # state.db's own wait is 5 s: a start that took all of it would run past this deadline and print nothing
    seed(home, [(FACT, [])], "hook_deadline_seconds = 4.5\n")
    context(hook(home, "user-prompt", prompt(ASK)))
    holder = sqlite3.connect(home / "state.db", isolation_level=None)
    holder.execute(f"BEGIN {lock}")
    try:
        assert "Active" in start(home, "compact")
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_a_compaction_before_any_recall_makes_no_state_db(home):
    seed(home, [(FACT, [])])
    assert "Active" in start(home, "compact")
    assert not (home / "state.db").exists()


def test_the_wait_for_state_db_is_a_part_of_what_the_deadline_leaves(home, monkeypatch):
    """A person may set a deadline shorter than the usual wait: the block still needs its time after it."""
    seed(home, [(FACT, [])])
    context(hook(home, "user-prompt", prompt(ASK)))
    from holomem import config, hooks
    from holomem.recall import Budget

    cfg = config.load(home / "config.toml")
    cfg.home, cfg.db_path = home, home / "memory_store.db"
    holder = sqlite3.connect(home / "state.db", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    monkeypatch.setattr(hooks, "COMPACT_WAIT", 30.0)  # longer than the deadline, on a slow machine too
    try:
        budget = Budget.seconds(4)
        hooks._compacted(cfg, "any", budget)
        assert budget.left() > 1
    finally:
        holder.execute("ROLLBACK")
        holder.close()
