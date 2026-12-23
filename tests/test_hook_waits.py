"""A process started for one message works while the endpoint of search by meaning answers, and the MCP server leaves it
less to do (2026-12-23: of 7 s after an update 3 went on the facts' analyses, and the wait for the endpoint was idle).

Requirements:
- the facts are read and the words' part is done between sending the message and the endpoint's answer, not after it;
- the block is the same to the byte with that work and without it, and when that work fails;
- work longer than embedding_timeout loses no answer that came in time; an endpoint that never answers is waited for no
  longer than before;
- the MCP server keeps the analyses an update made useless before any message or tool call needs them; failing at it, it
  still makes the vectors.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import pytest

from test_cold_start import kept
from test_hooks import seed
from test_mcp_server import Client
from test_meaning import FILLER, KEY, QUESTION, TARGET, Endpoint, cli, config, vectors

from holomem import config as settings
from holomem.engine import embeddings
from holomem.engine.retrieval import FactRetriever
from holomem.memory import Context, open_memory
from holomem.recall import Budget, recall
from holomem.state import State

FACTS = [*FILLER, TARGET, "Vera keeps the spare badge at the reception desk"]
ASKED = [QUESTION, "When does the gym close?", "What is the wifi password change about?", "Who calls on Saturday mornings?",
         "Where does Vera keep the badge?", "Which script prints the loaf?"]


class Waiting(Endpoint):
    """Answers once *ready* is set, or after *patience* seconds without it; *in_time* says which."""

    def __init__(self, patience: float):
        self.ready, self.in_time, self.patience, self.holding = threading.Event(), [], patience, False
        super().__init__()

    @property
    def requests(self) -> int:
        return self._requests

    @requests.setter
    def requests(self, count: int) -> None:  # a request arrived (Endpoint counts it before it answers)
        self._requests = count
        if count and self.holding:
            self.in_time.append(self.ready.wait(self.patience))


@pytest.fixture
def endpoint():
    ep = Waiting(patience=2.0)
    yield ep
    ep.close()


@pytest.fixture
def home(tmp_path, endpoint, monkeypatch) -> Path:
    place = tmp_path / "holo"
    seed(place, [(text, ["Vera"] if "Vera" in text else []) for text in FACTS], config(endpoint))
    (place / ".env").write_text(f"HOLO_TEST_EMBED_KEY={KEY}\n", encoding="utf-8")
    assert cli(place, "embed").returncode == 0
    monkeypatch.setenv("HOLOMEM_HOME", str(place))
    return place


def ask(question: str, session: str, *, warmed: bool = False) -> str:
    cfg, ctx = settings.load(), Context(client="codex", session_id=session)
    memory, state = open_memory(cfg, ctx), State(cfg.state_path)
    try:
        memory.warmed = warmed
        return recall(memory, state, ctx, question, Budget.seconds(20))
    finally:
        state.close()
        memory.close()


def test_the_facts_are_read_while_the_endpoint_answers(home, endpoint, monkeypatch):
    real = FactRetriever.relevant

    def relevant(self, *args, **kw):
        found = real(self, *args, **kw)
        endpoint.ready.set()  # the search and the relevance gate are done
        return found

    monkeypatch.setattr(FactRetriever, "relevant", relevant)
    endpoint.holding = True
    block = ask(QUESTION, "s1")
    assert endpoint.in_time == [True]
    assert TARGET in block and "(by meaning)" in block


def test_the_block_is_the_same_with_the_work_done_early(home):
    blocks = [(ask(q, f"early{i}"), ask(q, f"late{i}", warmed=True)) for i, q in enumerate(ASKED)]
    assert all(early == late for early, late in blocks)
    assert sum(bool(early) for early, _ in blocks) >= 4


def test_early_work_that_fails_changes_nothing(home, monkeypatch):
    expected, real, calls = ask(QUESTION, "s1", warmed=True), FactRetriever.search, []

    def search(self, *args, **kw):
        calls.append(kw.get("meaning"))
        if len(calls) == 1:
            raise RuntimeError("the first search")
        return real(self, *args, **kw)

    monkeypatch.setattr(FactRetriever, "search", search)
    assert ask(QUESTION, "s2") == expected != ""
    assert len(calls) == 2 and calls[0] is None


def embedder(endpoint, timeout: float) -> embeddings.Embedder:
    return embeddings.Embedder(embeddings.settings_from(
        {"embeddings": True, "embedding_url": endpoint.url, "embedding_model": "Fake-Embed-1", "embedding_timeout": timeout,
         "embedding_key_env": "HOLO_TEST_EMBED_KEY"}), values={"HOLO_TEST_EMBED_KEY": KEY})


def test_work_past_the_timeout_loses_no_answer(endpoint):
    asked = embedder(endpoint, 1.0)
    assert asked.query("what do I ride?", lambda: time.sleep(1.5)) is not None
    assert asked.status() == "ready"


def test_the_work_does_not_make_the_wait_longer(endpoint):
    endpoint.holding, endpoint.patience = True, 6.0
    asked, started = embedder(endpoint, 2.0), time.monotonic()
    assert asked.query("what do I ride?", lambda: time.sleep(1.5)) is None
    assert time.monotonic() - started < 3.0  # one after the other: 3.5
    endpoint.ready.set()


def drop_analyses(home: Path) -> None:
    conn = sqlite3.connect(home / "memory_store.db")
    with conn:
        conn.execute("DELETE FROM fact_analyses")
    conn.close()


def wait_for(done, seconds: float = 20) -> bool:
    until = time.monotonic() + seconds
    while time.monotonic() < until and not done():
        time.sleep(0.1)
    return done()


def test_the_server_keeps_the_analyses_before_a_message_needs_them(home):
    drop_analyses(home)
    client = Client(home, client="codex").start()
    try:
        assert wait_for(lambda: len(kept(home)) == len(FACTS))
    finally:
        client.close()


def test_a_server_that_cannot_keep_them_still_makes_the_vectors(home, monkeypatch):
    from holomem.mcp_server import Server

    def fill(self):
        raise RuntimeError("no analysis")

    monkeypatch.setattr(FactRetriever, "fill_analyses", fill)
    seed(home, [("The spare key hangs behind the kitchen door", [])])
    server = Server("codex")
    try:
        server.start_vectors()
        assert wait_for(lambda: vectors(home) == len(FACTS) + 1)
    finally:
        server.close()
