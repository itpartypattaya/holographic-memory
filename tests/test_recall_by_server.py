"""Recall answered by the running MCP server (`install --recall mcp`: a UserPromptSubmit hook of type mcp_tool calls
memory_recall), while SessionStart stays a process of its own.

Requirements:
- a compaction the SessionStart process saw ends the repeat window in the server that was running all along, for that
  session only, in the one store and with a store per project alike;
- a fact changed since it was shown is told through the server too, once, whether another process changed it or this
  very server did;
- a secret said in a sentence with no separator (the full review of 2026-12-23) reaches neither the line about
  a change nor, from any place of a long message, the embeddings endpoint.
"""
from __future__ import annotations

import json

import pytest

from test_after_compaction import start
from test_changed_since_shown import ASK, NEW, OLD, OTHER, write
from test_hooks import context, hook, prompt, seed
from test_long_messages import long
from test_mcp_server import Client
from test_meaning import Endpoint, store_with_vectors

SECRET = "Пароль почты Веры kotik2019"


@pytest.fixture
def home(tmp_path):
    return tmp_path / "holo"


def ask(server: Client, text: str, session: str = "s1", cwd: str = "") -> str:
    """The block, as the client reads it from the tool's answer."""
    reply = server.request("tools/call", {"name": "memory_recall",
                                          "arguments": {"prompt": text, "session_id": session, "cwd": cwd}})
    answer = reply["result"]["content"][0]["text"]
    return json.loads(answer)["hookSpecificOutput"]["additionalContext"] if answer else ""


@pytest.fixture
def serve(home):
    servers = []

    def starting() -> Client:
        servers.append(Client(home).start())
        return servers[-1]

    yield starting
    for server in servers:
        server.close()


def test_the_server_sees_the_compaction_another_process_was_told_of(home, serve):
    seed(home, [(OLD, [])])
    server = serve()
    assert OLD in ask(server, ASK) and OLD in ask(server, ASK, "s2")
    assert ask(server, ASK) == ""
    start(home, "compact")
    assert OLD in ask(server, ASK)
    assert ask(server, ASK, "s2") == ""  # another session's window stands


def test_the_same_with_a_store_per_project(home, serve, tmp_path, monkeypatch):
    home.mkdir(parents=True)
    (home / "config.toml").write_text('scope = "project"\n', encoding="utf-8")
    project = tmp_path / "club"
    project.mkdir()
    monkeypatch.chdir(project)
    server = serve()
    _, error = server.call("memory_add", content=OLD)
    assert not error
    assert OLD in ask(server, ASK, cwd=str(project)) and ask(server, ASK, cwd=str(project)) == ""
    payload = {"session_id": "s1", "cwd": str(project), "hook_event_name": "SessionStart", "source": "compact"}
    assert "Active" in context(hook(home, "session-start", payload), "SessionStart")
    assert OLD in ask(server, ASK, cwd=str(project))


def test_the_server_tells_of_a_change_once(home, serve):
    seed(home, [(OLD, [])])
    server = serve()
    assert OLD in ask(server, ASK)
    write(home, ["change_fact", [1, NEW], {}])  # another session's server
    assert f"- #1 has changed since it was shown here; now: {NEW}" in ask(server, OTHER).splitlines()
    assert ask(server, OTHER) == ""
    _, error = server.call("memory_end", fact_id=1)  # this very server
    assert not error
    assert f"- #1 no longer holds (ended since it was shown here): {NEW}" in ask(server, OTHER).splitlines()
    assert ask(server, OTHER) == ""


def test_a_secret_said_in_a_sentence_is_not_told_as_the_new_text(home):
    seed(home, [(OLD, [])])
    assert OLD in context(hook(home, "user-prompt", prompt(ASK)))
    write(home, ["change_fact", [1, SECRET], {}])
    text = context(hook(home, "user-prompt", prompt(OTHER)))
    assert "#1 has changed since it was shown here" in text and "kotik2019" not in text


@pytest.mark.parametrize("where", ["inside", "past the part read"])
def test_a_secret_said_in_a_sentence_keeps_a_long_message_home(home, where):
    endpoint = Endpoint()
    try:
        store_with_vectors(home, endpoint)
        before = endpoint.requests
        tail = "And one more line of the same letter. " * (0 if where == "inside" else 110)
        hook(home, "user-prompt", prompt(f"{long()} {tail}{SECRET}."))
        assert endpoint.requests == before
        hook(home, "user-prompt", prompt(f"{long()} {tail}"))
        assert endpoint.requests == before + 1
    finally:
        endpoint.close()
