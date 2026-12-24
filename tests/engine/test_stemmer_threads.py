"""A program that uses the engine as a library asks it from two threads at the same moment (hermes-plugin-holographic
issue #274, where two cron jobs of one minute did). holomem's own server and hooks read words one thread at a time.

Requirements, in the person's words:
- both threads get their facts: neither goes without them because the other was reading words at that moment;
- a word means the same whether one thread reads it or two do: a wrong stem says nothing and stays in the cache;
- nor is a wrong one written to disk: the store keeps the analysis of each fact for the next process.

A Snowball stemmer keeps the word it works on, and its place in it, on itself; the engine has one per language."""

from __future__ import annotations

import sqlite3
import sys
import threading
from contextlib import closing

import pytest

pytest.importorskip("snowballstemmer")

from holomem.engine import text
from holomem.engine.retrieval import FactRetriever
from holomem.engine.store import MemoryStore

# one text per way to a stemmer: stem (ru, en), the Arabic keys (_keys), words stemmed as written (_native_stems: tr),
# a word with ı in a text of another language (_undotted)
TEXTS = {
    "ru": "расходы показами напоминание договорились переезжает синхронизация рассказывала путешествиями",
    "en": "the travelling neighbours were discussing organizations and generalizations beautifully",
    "ar": "المكتبات والمدرسون يكتبون الرسائل للمهندسين ويسافرون بالسيارات",
    "tr": "bir toplantılarımızdan arkadaşlarımızla konuşuyorduk ve kitaplarındaki değerlendirmeler",
    "undotted": "the Kadıköylülerinden travelling Işıklarımızdan organizations Kapalıçarşılardan",
}

# a fact and the question it answers
FACTS = {"Соседи договорились о расходах на синхронизацию календарей":
         "О каких расходах договаривались соседи, что с синхронизацией календаря?",
         "Бабушка рассказывала о путешествиях с напоминаниями":
         "Что бабушка рассказывает про путешествие и напоминание?"}


@pytest.fixture
def often():
    """Threads change places every few steps instead of every 5 ms: what happens once in a long while happens in a
    second. The words and the stemmers are the real ones."""
    before = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    yield
    sys.setswitchinterval(before)


def _forget_words():
    """What a word was read as, forgotten: a program that runs for days meets new words all the time."""
    for value in vars(text).values():
        if getattr(value, "__module__", None) == text.__name__ and hasattr(value, "cache_clear"):
            value.cache_clear()


def _at_once(*jobs) -> list:
    """The jobs in threads of their own, started together; what each returned, or the exception it ended with."""
    start, out = threading.Barrier(len(jobs)), [None] * len(jobs)

    def run(i):
        start.wait()
        try:
            out[i] = jobs[i]()
        except Exception as exc:  # noqa: BLE001 - returned, and compared with what the job should have returned
            out[i] = exc

    threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in range(len(jobs))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "a thread never came back"
    return out


@pytest.mark.parametrize("lang", TEXTS)
def test_words_read_by_two_threads_at_once_have_the_keys_one_thread_gives_them(often, lang):
    words = TEXTS[lang].split()

    def read(order):
        return lambda: {w: [t.keys for t in text.analyze(f"{w} {TEXTS[lang]}").words] for w in order}

    _forget_words()
    alone = read(words)()
    assert all(any(len(keys) > 1 for keys in found) for found in alone.values()), "the fixture: no word has a stem"
    for _ in range(15):
        _forget_words()
        assert _at_once(read(words), read(words[::-1])) == [alone, alone]
        assert read(words)() == alone  # nor is a wrong one left in the cache


def test_two_threads_that_ask_at_once_both_get_their_facts(often, tmp_path):
    stores = [MemoryStore(tmp_path / "memory_store.db", hrr_dim=64) for _ in FACTS]  # one file, as two sessions have
    try:
        for fact in FACTS:
            stores[0].add_fact(fact)

        def ask(store, question):
            return lambda: [f["content"] for f in FactRetriever(store, hrr_dim=64).search(question)]

        for _ in range(15):
            _forget_words()
            found = _at_once(*(ask(s, q) for s, q in zip(stores, FACTS.values())))
            assert [isinstance(f, list) and fact in f for fact, f in zip(FACTS, found)] == [True, True], found
    finally:
        for store in stores:
            store.close()


def test_two_stores_filled_at_once_keep_on_disk_what_one_thread_would(often, tmp_path):
    """The kept analysis carries a digest of itself: a wrong stem in it is trusted until the fact or the rules change."""
    paths = [tmp_path / f"{name}.db" for name in ("ours", "theirs")]
    stores = [MemoryStore(path, hrr_dim=64) for path in paths]

    def kept(path):
        with closing(sqlite3.connect(path)) as conn:
            return conn.execute("SELECT * FROM fact_analyses ORDER BY fact_id").fetchall()

    def fill(store):  # as a process that has just started
        return lambda: FactRetriever(store, hrr_dim=64).fill_analyses()

    def forget():
        _forget_words()
        for path in paths:
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("DELETE FROM fact_analyses")

    try:
        said = [*TEXTS.values(), *FACTS]
        for store, order in zip(stores, (said, said[::-1])):  # not the same words first: one would find them cached
            for content in order:
                store.add_fact(content)
        alone = []
        for store, path in zip(stores, paths):
            forget()
            fill(store)()
            alone.append(kept(path))
        assert [len(rows) for rows in alone] == [len(said)] * 2, "the fixture: not every fact was kept"
        for _ in range(15):
            forget()
            assert _at_once(*map(fill, stores)) == [None, None]
            assert [kept(path) for path in paths] == alone
    finally:
        for store in stores:
            store.close()
