"""hermes-plugin-holographic issue #274, the second race: two threads ask one store at the same moment.

Requirement, in the person's words: I get my facts whatever another thread of the program does with the store at that
moment. All stores of one file in a process share one connection, and sqlite3 does not keep two threads apart inside one
statement of it: a read failed with InterfaceError (SQLITE_MISUSE), or answered with nothing and no error said so. What
keeps them apart is the store's lock, so nothing may use the connection without it. (holomem's server has a lock of its
own around every call; a program that uses the engine as a library has only the store's.)"""

from __future__ import annotations

import collections
import json
import sqlite3
import sys
import threading

import pytest

pytest.importorskip("numpy")

from holomem.engine.store import MemoryStore


class _Watched(sqlite3.Connection):
    """The real connection; it notes who used it, or read on from it, while their thread did not hold the store's lock."""
    lock = None
    alone = None

    def note(self):
        if self.lock is not None and not self.lock._is_owned():
            frame, where = sys._getframe(2), []
            while frame is not None and len(where) < 3:
                where.append(frame.f_code.co_name)
                frame = frame.f_back
            self.alone[" < ".join(where)] += 1

    def execute(self, *args):
        self.note()
        return self.cursor(_Rows).execute(*args)

    def executemany(self, *args):
        self.note()
        return self.cursor(_Rows).executemany(*args)


class _Rows(sqlite3.Cursor):
    def fetchone(self):
        self.connection.note()
        return super().fetchone()

    def fetchall(self):
        self.connection.note()
        return super().fetchall()

    def __next__(self):
        self.connection.note()
        return super().__next__()


@pytest.fixture
def server(holomem_server, tmp_path, monkeypatch):
    """holomem's server with the journal on: its tools and recall reach every part of the engine."""
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: connect(*a, **{"factory": _Watched, **k}))
    server = holomem_server(tmp_path / "holo", "experience = true\n")
    for content in ("Vera Lind told a story about the lighthouse", "Vera Lind keeps two bees"):
        _call(server, "memory_add", content=content, entities=["Vera Lind"])
    return server


def _call(server, tool: str, /, **args) -> dict:
    answer = server.request("tools/call", {"name": tool, "arguments": args})["result"]
    assert not answer["isError"], (tool, answer)
    return json.loads(answer["content"][0]["text"])


def _recall(server, prompt: str) -> str:
    result = server.request("tools/call", {"name": "memory_recall", "arguments": {"prompt": prompt, "session_id": "s1"}})
    return result["result"]["content"][0]["text"]


def _watch(server) -> collections.Counter:
    conn = server.store._conn
    assert isinstance(conn, _Watched), "the fixture: the store has a connection of its own"
    conn.alone = collections.Counter()
    conn.lock = server.store._lock
    return conn.alone


def test_the_watch_sees_a_read_without_the_lock(server):
    """The two tests below say something only if this one passes."""
    alone = _watch(server)
    server.store._conn.execute("SELECT 1").fetchone()
    assert sum(alone.values()) == 2  # the question and the answer


def test_recall_uses_the_shared_connection_only_under_the_lock(server):
    alone = _watch(server)
    assert "lighthouse" in _recall(server, "What story did Vera Lind tell about the lighthouse?")
    _call(server, "memory_change", fact_id=1, content="Vera Lind told a story about the harbour")
    assert "harbour" in _recall(server, "What story did Vera Lind tell about the harbour?")
    assert alone == {}


def test_a_tool_call_uses_the_shared_connection_only_under_the_lock(server):
    first = _call(server, "memory_add", content="Vera Lind likes plum juice", entities=["Vera Lind"])["fact_id"]
    second = _call(server, "memory_add", content="Vera Lind likes plum juice best", entities=["Vera Lind"])["fact_id"]
    alone = _watch(server)
    asked = [("memory_add", {"content": "Vera Lind lives in Vela", "entities": ["Vera Lind"], "origin": "said"}),
             ("memory_merge", {"fact_id": first, "from": [second]}),
             ("memory_history", {"fact_id": first}), ("memory_history", {"fact_id": second}),
             ("memory_change", {"fact_id": 1, "content": "Vera Lind told a story about the harbour"}),
             ("memory_revert", {"fact_id": 1}),
             ("memory_correct", {"fact_id": 1, "content": "Vera Lind told a tale about the lighthouse"}),
             ("memory_feedback", {"fact_id": first, "action": "confirmed"}),
             ("memory_update", {"fact_id": first, "keywords": ["drink"]}),
             ("memory_end", {"fact_id": 2}),
             ("memory_search", {"query": "plum juice"}), ("memory_search", {"query": "juice", "as_of": "today"}),
             ("memory_probe", {"entity": "Vera Lind"}), ("memory_related", {"entity": "Vera Lind"}),
             ("memory_reason", {"entities": ["Vera Lind"]}),
             ("memory_entity", {"action": "alias", "name": "Vera Lind", "other": "Verunya"}),
             ("memory_probe", {"entity": "Verunya"}),
             *((f"memory_{name}", {}) for name in ("list", "stats", "review", "export", "entities", "contradict", "enrich")),
             ("memory_experience", {"action": "recent"}),
             ("memory_entity", {"action": "delete", "names": ["Vera Lind"]}), ("memory_forget", {"fact_id": first})]
    for name, args in asked:
        _call(server, name, **args)
    assert alone == {}


def test_two_threads_asking_the_same_question_both_get_the_answer(tmp_path):
    """The race itself, with nothing watched: two stores of one file, as two parts of a program open them."""
    stores = [MemoryStore(tmp_path / "memory_store.db", hrr_dim=64) for _ in range(2)]
    seen, before = [collections.Counter() for _ in stores], sys.getswitchinterval()

    def ask(store, answers):
        for _ in range(5000):
            try:
                answers[store.history_ready()] += 1
            except sqlite3.Error as exc:
                answers[type(exc).__name__] += 1

    threads = [threading.Thread(target=ask, args=job, daemon=True) for job in zip(stores, seen)]
    sys.setswitchinterval(1e-6)
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
    finally:
        sys.setswitchinterval(before)
    assert not any(t.is_alive() for t in threads), "a thread never came back"
    for store in stores:
        store.close()
    assert seen == [{True: 5000}, {True: 5000}]


def test_a_write_is_not_undone_with_another_threads_failed_change(tmp_path):
    """What one thread wrote stays when the change another thread had open at that moment fails and is rolled back."""
    stores = [MemoryStore(tmp_path / "memory_store.db", hrr_dim=64) for _ in range(2)]
    opened, written = threading.Event(), threading.Event()

    def write():
        opened.wait(10)
        stores[1]._write("INSERT INTO meta (key, value) VALUES ('mine', 'kept')")
        written.set()

    thread = threading.Thread(target=write, daemon=True)
    thread.start()
    with pytest.raises(RuntimeError, match="the other change failed"), stores[0]._tx():
        stores[0]._write("INSERT INTO meta (key, value) VALUES ('theirs', 'half')")
        opened.set()
        written.wait(1)  # time enough to write into this transaction; under the lock it waits for the end of it
        raise RuntimeError("the other change failed")
    thread.join(timeout=60)
    assert written.is_set(), "the write never came back"
    assert [stores[0]._meta(key) for key in ("theirs", "mine")] == [None, "kept"]
    for store in stores:
        store.close()


class _Notes(dict):
    """What the stores of one file note about it, with a stop: once *flag* reads "yes", the reader is let go on, and
    the thread that read it waits until the reader has written its own answer."""
    flag, go, noted = None, None, None

    def get(self, key, default=None):
        value = super().get(key, default)
        if key == self.flag and value:
            self.go.set()
            self.noted.wait(10)
        return value


def _reader_with_an_old_answer(path, flag: str | None, ready: str, wait: float = 1):
    """A thread that opened the file to read, asked whether a table is there before any writer made it, and was stopped
    before it could note the "no". Under the store's lock it holds everyone else up instead, until it gives up waiting."""
    reader = MemoryStore(path, hrr_dim=64, migrate=False)
    notes = _Notes(reader._entry)
    notes.flag, notes.go, notes.noted = flag, threading.Event(), threading.Event()
    reader._entry = MemoryStore._shared[reader._key] = notes
    asked, read = threading.Event(), reader.read

    def stopped(*args):
        rows = read(*args)
        asked.set()
        notes.go.wait(wait)
        return rows

    def ask():
        reader.read = stopped
        reader._one = lambda *args: next(iter(stopped(*args)), None)
        getattr(reader, ready)()
        notes.noted.set()

    thread = threading.Thread(target=ask, daemon=True)
    thread.start()
    assert asked.wait(10), "the reader never asked"
    return reader, thread


@pytest.mark.parametrize("flag, ready", [("merges", "_merges_ready"), ("version_names", "_version_names_ready"),
                                         ("confirmations", "_confirmations_ready")])
def test_a_readers_old_no_does_not_replace_the_writers_yes(tmp_path, flag, ready):
    path = tmp_path / "memory_store.db"
    reader, thread = _reader_with_an_old_answer(path, flag, ready)
    writer = MemoryStore(path, hrr_dim=64)
    assert getattr(writer, ready)() is True  # asks the file, or finds the note of its own migration
    assert getattr(writer, ready)() is True  # finds the note: here the reader's "no" came in between
    thread.join(timeout=60)
    assert not thread.is_alive()
    writer.close()
    reader.close()


def test_forget_erases_the_merged_copy_while_another_thread_reads(tmp_path):
    """The person says "forget it": the copy merged into the fact goes too, whatever a reader of the file does then."""
    path = tmp_path / "memory_store.db"
    reader, thread = _reader_with_an_old_answer(path, None, "_merges_ready", wait=3)
    writer = MemoryStore(path, hrr_dim=64)
    kept, copy = writer.add_fact("Vera Lind likes plum juice best"), writer.add_fact("Vera Lind likes plum juice")
    writer.merge_facts(kept, [copy])
    group = writer._merge_group

    def copies(keep):  # the reader's "no" comes in between when the forget asks which copies go with the fact
        writer._entry.flag = "merges"
        return group(keep)

    writer._merge_group = copies
    writer.forget_fact(kept)
    thread.join(timeout=60)
    assert not thread.is_alive()
    left = [row[0] for row in writer.read("SELECT content FROM fact_versions WHERE content LIKE '%plum%'")]
    writer.close()
    reader.close()
    assert left == []
