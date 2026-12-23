"""Recall in a process started for one message (Codex, and Claude Code with command hooks): what an earlier process
worked out about the facts is there, and nothing else changes.

Requirements:
- from the second message on, the work does not grow with the store: neither the facts nor the known names are analysed
  again (counted as analyses, not seconds), and the biggest screen patterns are not compiled before a text needs them;
- the block is the same to the byte whether the analyses were kept, made now, damaged, or left by other rules, in every
  language the engine reads;
- a fact forgotten, by this version or by a program that knows nothing of the kept analyses, leaves no word of it in
  the file; one forgotten or changed while it was being analysed does not come back;
- a fact that holds a secret is not written a second time;
- a busy store delays nothing, and a hook cut halfway leaves the next one less to do.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from test_hooks import ROOT, context, hook, prompt, seed

from holomem.engine import text
from holomem.engine.retrieval import FactRetriever
from holomem.engine.store import MemoryStore

# One process, one message: the block, how many texts were analysed, and the longest pattern compiled on the way
CHILD = textwrap.dedent("""
    import json, re, sys
    sys.path.insert(0, sys.argv[1])
    longest, compiled = [0, 0], re.compile
    stage = 0
    def compile(pattern, flags=0):
        if isinstance(pattern, str):
            longest[stage] = max(longest[stage], len(pattern))
        return compiled(pattern, flags)
    re.compile = compile
    from holomem import config, hooks
    from holomem.engine import retrieval, screen, store, text
    stage = 1
    asked = {"prompt": sys.argv[2], "session_id": sys.argv[3], "cwd": ""}
    block = hooks.run("user-prompt", "codex", asked, config.load())
    print(json.dumps({"block": block, "analysed": text.analyze.cache_info().misses, "import": longest[0],
                      "recall": longest[1]}))
""")

FACTS = {
    "en": "The billing service restarts every night on the staging server",
    "ru": "Перезапуск сервиса оплаты Яны делают ночью на сервере",
    "de": "Der Zahnarzttermin ist am Montag und die Familienkatze bleibt zu Hause",
    "de2": "Der Zahnarzt ist nett und wohnt nicht weit",
    "es": "La reunión fue en Lisboa y las veces anteriores en Oporto",
    "fr": "Le rendez-vous est à l'hôpital avec le médecin",
    "pt": "As reuniões são às sextas-feiras no escritório",
    "it": "La riunione dell'ufficio è nel pomeriggio di martedì",
    "nl": "De sleutel van het kantoor ligt niet in de lade",
    "pl": "Szkoła jest blisko, a klucz leży w szufladzie",
    "tr": "Kitabı masada bıraktım ve Ankara'da toplantı var",
    "id": "Dia membeli buku untuk pekerjaan yang sudah selesai",
    "ar": "موعد الطبيب يوم الاثنين في المدينة",
    "hi": "डॉक्टर से मुलाकात सोमवार को है",
    "bn": "ডাক্তারের সাথে দেখা সোমবার",
    "zh": "用户用keyring保存密钥，研究生命科学",
    "ja": "引越しは来週の締切の後です",
    "ko": "회의는 월요일에 사무실에서 합니다",
    "th": "ประชุมวันจันทร์ที่สำนักงาน",
    "en2": "The payment was the talk of the town",
    "id2": 'Host pve-01 runs "node\\server" v0.21.6 on port 8095',
}
QUESTIONS = ["When does the billing service restart?", "Когда перезапускают сервис оплаты у Яне?", "Что с сервером у Яны?",
             "Wann ist der Termin beim Zahnarzt?", "¿Dónde va a ser la reunión?", "Où est le rendez-vous du médecin ?",
             "Quando são as reuniões do escritório?", "Dov'è la riunione?", "Waar ligt de sleutel?", "Gdzie jest klucz?",
             "Kitap nerede?", "buku pekerjaan", "server", "متى موعد الطبيب؟", "डॉक्टर से कब मिलना है?", "ডাক্তার কবে?",
             "keyring保存在哪里？", "研究什么科学？", "締切はいつ？", "회의 언제", "ประชุมเมื่อไหร่",
             "What runs on pve-01?", "port 8095", "Katze", "Who is the payer?",
             "Wann ist der Zahnarzttermin und wo?"]


@pytest.fixture
def home(tmp_path) -> Path:
    return tmp_path / "holo"


def ask(home: Path, question: str, session: str) -> dict:
    proc = subprocess.run([sys.executable, "-I", "-c", CHILD, str(ROOT), question, session], capture_output=True,
                          env={**os.environ, "HOLOMEM_HOME": str(home)}, timeout=120)
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")[-1500:]
    seen = json.loads(proc.stdout)
    seen["block"] = json.loads(seen["block"])["hookSpecificOutput"]["additionalContext"] if seen["block"] else ""
    return seen


def kept(home_or_db: Path) -> dict:
    db = home_or_db if home_or_db.suffix == ".db" else home_or_db / "memory_store.db"
    conn = sqlite3.connect(db)
    try:
        return {row[0]: row[1:] for row in conn.execute("SELECT fact_id, digest, folded, seamed, data FROM fact_analyses")}
    finally:
        conn.close()


@pytest.fixture
def opened(tmp_path):
    """The engine over one file, as many times as a test asks: each a process of its own as far as its caches go."""
    stores = []

    def open_(name: str = "a.db", **kw) -> FactRetriever:
        text.analyze.cache_clear()
        stores.append(MemoryStore(tmp_path / name, **kw))
        return FactRetriever(stores[-1])

    yield open_
    for store in stores:
        store.close()


def scan(retriever: FactRetriever) -> dict:
    """Every fact's analysis, as a message with a known name reads them, then what recall does once it has its facts."""
    found = {fact_id: a for fact_id, _, a in retriever._texts()}
    retriever.keep_analyses()
    return found


def test_a_message_does_not_analyse_the_store_again(home, tmp_path):
    """Twice as many facts and names, the same work: the second process analyses the message and its words only."""
    names = ["Соня", "Марк", "Лиза", "Олег", "Вера", "Глеб", "Нина", "Тимур"]
    work = {}
    for size in (40, 80):
        place = tmp_path / f"holo{size}"
        seed(place, [(f"{names[i % 8]}{i} Орлова держит ключ номер {i} от склада в городе {i * 7}", [f"{names[i % 8]}{i} Орлова"])
                     for i in range(size)])
        question = "Какой ключ от склада у Орловой?"
        first = ask(place, question, "s1")
        second = ask(place, question, "s2")
        assert second["block"] == first["block"] != ""
        work[size] = second["analysed"]
    assert work[80] == work[40] < 15


def test_the_biggest_patterns_wait_for_a_text_that_needs_them(home):
    seed(home, [("Соня любит гулять у моря", []), ("Марк любит гулять в горах", [])])
    seen = ask(home, "Где любит гулять Соня?", "s1")
    assert "у моря" in seen["block"]
    assert seen["import"] < 4000 and seen["recall"] < 4000


def test_the_block_is_the_same_kept_or_not_in_every_language(tmp_path, opened):
    """Every question against every fact: what is found, in what order and how strongly, and what the gate lets in."""
    fresh = opened("fresh.db")
    for fact in FACTS.values():
        fresh.store.add_fact(fact, tags="keywords, ключевое слово")
    fresh.store.add_fact("Яна учит испанский", tags="")
    fresh.store._declare(fresh.store.count_facts(), ["Яна"])

    def answers(retriever) -> list:
        out = []
        for question in QUESTIONS:
            found = retriever.search(question, min_trust=0.0, limit=30)
            gate = retriever.relevant(question, found)
            out.append(([(f["fact_id"], f["score"]) for f in found], [f["fact_id"] for f in gate]))
        return out

    first = answers(fresh)
    assert sum(bool(gate) for _, gate in first) > len(QUESTIONS) / 2  # the questions do ask about these facts
    fresh.keep_analyses()  # as recall does beside a block
    fresh.store.close()
    again = opened("fresh.db")
    assert len(kept(tmp_path / "fresh.db")) == len(FACTS) + 1
    assert answers(again) == first


def test_a_kept_analysis_answers_as_the_analysis_itself(opened, tmp_path):
    """Term by term, the match of the kept form is the match of text.analyze: also a root, a compound's part, a verb's
    other form and an identifier, and no term is turned away that the fact holds (FactAnalysis.may_hold)."""
    retriever = opened()
    for fact in FACTS.values():
        retriever.store.add_fact(fact)
    scan(retriever)
    retriever.store.close()
    found = scan(opened())
    terms = [t for said in [*QUESTIONS, *FACTS.values(), "nightly service reunión ir gehen Katzen Hause teacher ночной"]
             for t in text.query_terms(said)]
    strengths = set()
    for (_, held), fact in zip(sorted(found.items()), FACTS.values()):
        real = text.analyze(f"{fact} ")
        for term in terms:
            assert term.match(held) == term.match(real), (term.word, fact)
            strengths.add(term.match(real))
        for name in ("text", "seamed", "bag", "keys", "heads", "mods", "roots", "lang_keys", "lemma_keys", "german",
                     "dutch", "suffix_words"):
            assert getattr(held, name) == getattr(real, name), (name, fact)
        assert held.stems == text.content_stems(f"{fact} ")
    assert strengths >= {0.0, 0.6, 1.0}


@pytest.mark.parametrize("damage", [
    "UPDATE fact_analyses SET data = '{\"bag\": []}'",
    "UPDATE fact_analyses SET data = substr(data, 1, 40)",
    "UPDATE fact_analyses SET folded = 'nothing'",
    "UPDATE fact_analyses SET digest = 'made by other rules'",
    "UPDATE fact_analyses SET data = (SELECT data FROM fact_analyses WHERE fact_id = 2), "
    "digest = (SELECT digest FROM fact_analyses WHERE fact_id = 2)",
    "DELETE FROM fact_analyses WHERE fact_id = 1",
])
def test_a_damaged_or_foreign_row_is_made_again(home, damage):
    seed(home, [("Соня хранит ключ от склада у моря", []), ("Марк хранит ключ от гаража", [])])
    question = "Где ключ от склада?"
    first = ask(home, question, "s1")["block"]
    whole = kept(home)
    conn = sqlite3.connect(home / "memory_store.db")
    with conn:
        conn.execute(damage)
    conn.close()
    assert kept(home) != whole
    assert ask(home, question, "s2")["block"] == first != ""
    assert kept(home) == whole


def test_other_rules_make_every_row_again(opened, monkeypatch, tmp_path):
    retriever = opened()
    retriever.store.add_fact("The teacher walks at night")
    scan(retriever)
    before = kept(tmp_path / "a.db")
    retriever.store.close()
    monkeypatch.setattr(text, "_ROOTS", False)
    for cached in (text.stem, text._keys):
        cached.cache_clear()
    (held,) = scan(opened()).values()
    assert held.roots == frozenset() and kept(tmp_path / "a.db") != before


def test_the_bytecode_python_writes_is_no_rule(tmp_path, monkeypatch):
    """The first run after an install leaves bytecode beside the word lists: no rule changed, and the second run does not
    analyse every fact again. A word list that did change is another rule."""
    from holomem.engine import analyses

    engine = Path(analyses.__file__).parent
    shutil.copytree(engine, tmp_path / "engine", ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(analyses, "__file__", str(tmp_path / "engine" / "analyses.py"))
    lists = tmp_path / "engine" / "dictionaries"

    def rules() -> bytes:
        analyses._sources.cache_clear()
        return analyses.rules()

    try:
        first = rules()
        (lists / "__pycache__").mkdir()
        (lists / "__pycache__" / "cjk_fold.cpython-312.pyc").write_bytes(b"bytecode")
        assert rules() == first
        with open(lists / "en_derivation" / "01.tsv", "a", encoding="utf-8") as fh:
            fh.write("one\tmore\n")
        assert rules() != first
    finally:
        analyses._sources.cache_clear()


WORD = "квинтэссенция"


def on_disk(db: Path) -> list[str]:
    """The files of the store that hold the start of WORD, whatever its ending."""
    start = WORD[:10].encode()
    return [p.name for p in db.parent.glob(db.name + "*") if start in p.read_bytes()]


@pytest.mark.parametrize("how", ["forget", "merged", "another program"])
def test_a_forgotten_fact_leaves_no_word_in_the_file(opened, tmp_path, how):
    retriever, db = opened(), tmp_path / "a.db"
    store = retriever.store
    keep = store.add_fact("Соня гуляет у моря")
    gone = store.add_fact(f"Соня записала: {WORD} вкуса")
    scan(retriever)
    assert WORD in kept(db)[gone][-1] and on_disk(db)
    if how == "forget":
        store.forget_fact(gone)
    elif how == "merged":  # the copy is no current fact any more: its analysis goes at once, its text with the forget
        store.merge_facts(keep, [gone], accept_loss=True)
        assert gone not in kept(db)
        store.forget_fact(keep)
    else:  # an older version, or anything else that deletes the row and knows of no analyses
        store.close()
        conn = sqlite3.connect(db, isolation_level=None)
        conn.execute("DELETE FROM facts WHERE fact_id = ?", (gone,))
        conn.execute("DELETE FROM fact_versions WHERE fact_id = ?", (gone,))
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
    assert gone not in kept(db)
    assert on_disk(db) == []


def test_a_changed_text_or_tag_takes_its_analysis_with_it(opened, tmp_path):
    retriever, db = opened(), tmp_path / "a.db"
    fact_id = retriever.store.add_fact(f"Соня записала: {WORD} вкуса")
    scan(retriever)
    retriever.store.update_fact(fact_id, content="Соня гуляет у моря")
    assert kept(db) == {}
    scan(retriever)
    assert WORD not in kept(db)[fact_id][-1]
    retriever.store.update_fact(fact_id, tags="прогулка")
    assert kept(db) == {}
    assert "прогулк" in scan(retriever)[fact_id].raw and "прогулк" in kept(db)[fact_id][-1]


@pytest.mark.parametrize("after", ["forgotten", "changed"])
def test_a_fact_gone_while_it_was_analysed_is_not_kept(opened, tmp_path, after):
    """The hook read the fact, another session's forget came, then the hook writes what it made of it."""
    retriever, db = opened(), tmp_path / "a.db"
    store = retriever.store
    fact_id = store.add_fact(f"Соня записала: {WORD} вкуса")
    (fact,) = [dict(r) for r in store.read("SELECT fact_id, content, tags FROM facts")]
    assert WORD in retriever.analysis(fact).raw and kept(db) == {}  # made, not yet written
    if after == "forgotten":
        store.forget_fact(fact_id)
    else:
        store.update_fact(fact_id, content="Соня гуляет у моря")
    retriever.keep_analyses()
    assert kept(db) == {}
    assert after == "changed" or on_disk(db) == []


def test_a_secret_is_not_written_a_second_time(opened, tmp_path):
    """Written by an older release or another program: recall keeps it out of a prompt, and its words stay where they
    were, in the fact only."""
    retriever, db = opened(), tmp_path / "a.db"
    plain = retriever.store.add_fact("Соня гуляет у моря")
    for secret in ("Пароль почты Веры: kotik2019!", "OPENAI_API_KEY=sk-proj-abcdefghijklmnop1234"):
        retriever.store.add_fact(secret)
    assert len(scan(retriever)) == 3
    assert list(kept(db)) == [plain]


def test_a_busy_store_delays_nothing(opened, tmp_path):
    retriever, db = opened(), tmp_path / "a.db"
    retriever.store.add_fact("The billing service restarts at night")
    other = sqlite3.connect(db, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        began = time.monotonic()
        found = retriever.search("When does the billing service restart?")
        held = scan(retriever)
        retriever.keep_analyses()
        assert time.monotonic() - began < 8  # a wait for the lock is 10 s
        assert found and held
    finally:
        other.execute("ROLLBACK")
        other.close()
    assert kept(db) == {}
    retriever.keep_analyses()
    assert len(kept(db)) == 1


def test_a_hook_cut_halfway_leaves_the_next_one_less_to_do(opened, tmp_path, monkeypatch):
    from holomem.engine import analyses

    retriever, db = opened(), tmp_path / "a.db"
    for i in range(80):
        retriever.store.add_fact(f"Shelf {i} holds box {i * 3}")
    real, done = analyses.FactAnalysis.of.__func__, []

    def of(cls, said):
        if len(done) == 70:
            raise KeyboardInterrupt
        done.append(said)
        return real(cls, said)

    monkeypatch.setattr(analyses.FactAnalysis, "of", classmethod(of))
    with pytest.raises(KeyboardInterrupt):
        retriever._texts()
    assert len(kept(db)) >= 60


def test_a_store_opened_to_read_is_not_written(opened, tmp_path):
    first = opened()
    first.store.add_fact("The billing service restarts at night")
    first.store.close()
    reader = opened(migrate=False)
    assert scan(reader)
    assert kept(tmp_path / "a.db") == {}


def test_the_real_hook_keeps_what_it_made(home):
    seed(home, [("The billing service restarts at night", [])])
    assert "billing" in context(hook(home, "user-prompt", prompt("When does the billing service restart?"), client="codex"))
    assert len(kept(home)) == 1


def test_a_store_whose_analyses_cannot_be_written_still_answers(opened, monkeypatch):
    """A damaged page under the table of analyses is an sqlite3.DatabaseError, not a busy store: the block stands."""
    retriever = opened()
    retriever.store.add_fact("The billing service restarts at night")
    real = retriever.store._tx

    def damaged():
        raise sqlite3.DatabaseError("database disk image is malformed")

    assert retriever.search("When does the billing service restart?")
    monkeypatch.setattr(retriever.store, "_tx", damaged)
    retriever.keep_analyses()
    monkeypatch.setattr(retriever.store, "_tx", real)
    retriever.keep_analyses()  # kept for the next time
    assert len(retriever.store.analyses([1])) == 1
