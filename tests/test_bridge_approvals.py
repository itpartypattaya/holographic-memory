"""Phase F5 of the fact bridge `bridge/1` on the PC (docs/bridge.md 5, 13, 14): the owner's answers —
`holomem bridge candidates|show|resolve <pair>`.

Requirements, in the user's words:
- nothing of the PC's store leaves for the Hermes agent before the person approved that exact revision; approving is
  not saying the fact is true, and it leaves the fact's origin as it was (T-APR-01);
- the person sees the facts in batches of at most 10 about one topic, and is told, the first time, that the texts
  shown enter the session's model and history (5.1);
- the answer ("all", "all but 2", "none", "never such") applies to exactly the facts that were shown, even when the
  list of waiting facts changed since (T-APR-02); a fact edited after it was shown is not approved by that answer —
  it is asked again (T-APR-03); a fact forgotten while it waited is never shown (T-APR-09);
- a fact Hermes sent into the inbox is offered for moving into the main store only after the pair's delay (7 days by
  default), and the person's "yes" lets the next sync move it (13);
- nothing of this exists without a configured pair, and `candidates` never prints a text or a name.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from bridge_world import PAIR, TEXT_A, TEXT_B, TEXT_C, TEXT_K, TEXTS, World, assert_absent

pytest.importorskip("numpy")

NAME_ONE, NAME_TWO = "Zorblat Station", "Quellmark Depot"  # declared names: never printed by candidates
ALPHA = [f"Fact {i:02d} of the alpha set: shelf {i} holds the {w} kit." for i, w in
         enumerate(["red", "blue", "green", "gold", "grey", "pink", "teal", "lime", "navy", "plum", "rose", "jade"], 1)]
BETA = [f"Fact {i:02d} of the beta set: drawer {i} holds a {w} cable." for i, w in
        enumerate(["short", "long", "thin", "flat"], 1)]
ALL_TEXTS = (*TEXTS, *ALPHA, *BETA, NAME_ONE, NAME_TWO)


@pytest.fixture
def home(tmp_path, monkeypatch):
    from test_bridge_f1_store import ROOT

    monkeypatch.setenv("HOLOMEM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    return tmp_path


def _open(path: Path):
    from holomem.engine.store import MemoryStore
    from holomem.memory import LocalTime

    path.parent.mkdir(parents=True, exist_ok=True)
    return MemoryStore(path, tz=LocalTime())


class Pc:
    """holomem as the sending side: its global store is the pair's source, a Hermes-side store (spoken to through the
    holomem endpoint, as the other tests do) receives — at that side's own receiving path, in a home of its own
    (8.8: an endpoint makes a receiving store only there)."""

    def __init__(self, tmp: Path):
        from holomem.bridge.orchestrator import create_pair
        from holomem.engine.home import home

        self.main = home() / "memory_store.db"
        self.other = tmp / "hermes"
        self.recv = self.other / "bridge" / PAIR / "inbox.db"
        self.store(lambda s: None)
        create_pair(PAIR, [{"label": "global", "side": "holomem", "role": "source", "path": str(self.main)},
                           {"label": "mia", "side": "hermes", "role": "receiver", "path": str(self.recv),
                            "endpoint": {"local": [sys.executable, "-m", "holomem", "bridge", "endpoint", "--db",
                                                   str(self.recv)]}}], ["holomem->hermes"])
        self.outputs: list[str] = []

    def store(self, fn, path: Path | None = None):
        from holomem.engine.store import MemoryStore

        path = path or self.main
        s = _open(path)
        try:
            return fn(s)
        finally:
            s.close()
            MemoryStore.release_all_under(path.parent)

    def add(self, text: str, *, names=(), category: str = "general", origin: str | None = None) -> int:
        return self.store(lambda s: s.add_fact_status(text, category=category, entities=list(names),
                                                      source={"origin": origin} if origin else None)[0])

    def rows(self, sql: str, params=(), path: Path | None = None) -> list[dict]:
        return self.store(lambda s: [dict(r) for r in s.read(sql, params)], path)

    def show(self, purpose="send", **kw) -> dict:
        from holomem.bridge import approvals

        return approvals.show(PAIR, purpose, **kw)  # the moment of showing: texts allowed (14)

    def resolve(self, batch_id: str, answer: str, **kw) -> dict:
        from holomem.bridge import approvals

        found = approvals.resolve(PAIR, batch_id, answer, **kw)
        self.outputs.append(json.dumps(found, ensure_ascii=False))
        return found

    def candidates(self, **kw) -> dict:
        from holomem.bridge import approvals

        found = approvals.candidates(PAIR, **kw)
        self.outputs.append(json.dumps(found, ensure_ascii=False))
        return found

    def approvals(self) -> list[dict]:
        return self.rows("SELECT fact_id, fingerprint, decision, decided_by, batch_id FROM bridge_approvals "
                         "ORDER BY fact_id, decision")

    def sync(self):
        from holomem.bridge import transport
        from holomem.bridge.endpoint import answer
        from holomem.bridge.orchestrator import Orchestrator

        def call(store, request):
            raw = json.dumps(request, ensure_ascii=False).encode("utf-8")
            mine = os.environ["HOLOMEM_HOME"]
            os.environ["HOLOMEM_HOME"] = str(self.other) if store["label"] == "mia" else mine
            try:
                status, reply = answer(raw, Path(store["path"]))
            finally:
                os.environ["HOLOMEM_HOME"] = mine
            return transport.Answer(status, json.loads(json.dumps(reply, ensure_ascii=False)))

        report = Orchestrator(PAIR, call=call).sync()
        self.outputs.append(report.text())
        return report


@pytest.fixture
def pc(home):
    world = Pc(home)
    yield world
    for blob in world.outputs:  # candidates (what a dream may queue), answers to resolve, reports: no text (14)
        assert_absent(blob.encode("utf-8"), ALL_TEXTS)


def _files(folder: Path) -> dict:
    from holomem.engine.store import MemoryStore

    MemoryStore.release_all_under(folder)  # SQLite's own -wal / -shm of a reader left aside (T-DRY-01 does the same)
    return {p.name: p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()
            and not p.name.endswith(("-wal", "-shm"))}


def cli(*args: str) -> tuple[int, bytes, bytes]:
    done = subprocess.run([sys.executable, "-m", "holomem", "bridge", *args], capture_output=True,
                          stdin=subprocess.DEVNULL, env=os.environ.copy(), timeout=120)
    return done.returncode, done.stdout, done.stderr


# -- candidates: batches, no text ---------------------------------------------------------------------------------------

def test_candidates_are_batches_of_at_most_ten_facts_of_one_topic_and_print_no_text(pc):
    alpha = [pc.add(t, names=[NAME_ONE]) for t in ALPHA]
    beta = [pc.add(t, names=[NAME_TWO]) for t in BETA[:2]]
    loose = [pc.add(t, category="work") for t in BETA[2:]]
    before = _files(pc.main.parent)
    assert cli("candidates", PAIR, "--json")[1].startswith(b'{"pair": "p1", "send": {"pending": 16, "batches": []}')
    assert _files(pc.main.parent) == before, "candidates reads only (2.7): no identity, no table, no file"
    assert pc.sync().code == "ok"  # the first contact gives the store its identity, and so addresses (3.1)
    code, out, err = cli("candidates", PAIR, "--json")
    assert code == 0 and err == b""
    found = json.loads(out)
    assert found["send"]["pending"] == 16 and found["move"] == {"pending": 0, "held": 0, "batches": []}
    batches = found["send"]["batches"]
    assert [(b["topic"], len(b["items"])) for b in batches] == [("entity", 10), ("entity", 2), ("category", 2),
                                                               ("entity", 2)]
    assert all(len(b["items"]) <= 10 for b in batches)
    ids = [[int(i[1].split(":")[1]) for i in b["items"]] for b in batches]
    assert ids == [alpha[:10], alpha[10:], loose, beta], "one topic per batch, the biggest topic first"
    assert [i[0] for i in batches[1]["items"]] == [1, 2] and all(i[2].startswith("f1:") for b in batches
                                                                 for i in b["items"])
    plain = cli("candidates", PAIR)
    assert plain[0] == 0 and b"send 16 waiting" in plain[1]
    for blob in (out, err, plain[1], plain[2]):
        assert_absent(blob, ALL_TEXTS)
        assert b"general" not in blob and b"work" not in blob, "no category either"


def test_without_a_pair_nothing_is_read_or_written(home):
    code, out, err = cli("candidates", "nopair", "--json")
    assert (code, out) == (2, b"pair nopair: no_pair\n")
    assert cli("show", "nopair")[:2] == (2, b"pair nopair: no_pair\n")
    assert cli("resolve", "nopair", "0" * 32, "all")[:2] == (2, b"pair nopair: no_pair\n")
    assert not (home / "home").exists() or not any((home / "home").rglob("*.db"))


# -- show ------------------------------------------------------------------------------------------------------------

def test_the_first_batch_tells_where_the_text_goes_and_later_ones_do_not(pc):
    # revision 5 (Anton, 12.12.2026): one batch of every waiting fact, each with its topic — no longer one topic a batch
    pc.add(ALPHA[0], names=[NAME_ONE])
    pc.add(ALPHA[1], names=[NAME_ONE])
    pc.add(BETA[0], category="work")
    first = pc.show()
    assert "notice" in first and "history of this session" in first["notice"]
    assert [(f["n"], f["text"], f["topic"]) for f in first["facts"]] == [
        (1, ALPHA[0], {"kind": "entity", "name": NAME_ONE}), (2, ALPHA[1], {"kind": "entity", "name": NAME_ONE}),
        (3, BETA[0], {"kind": "category", "name": "work"})]
    assert first["waiting_after"] == 0
    pc.resolve(first["batch_id"], "all_but", but=[3])
    pc.add(BETA[1], category="work")
    second = pc.show()
    assert "notice" not in second and [f["text"] for f in second["facts"]] == [BETA[1]]


def test_t_apr_09_a_fact_forgotten_while_its_batch_waits_is_dropped_when_shown(pc, monkeypatch):
    from holomem.bridge import approvals

    one, two = pc.add(ALPHA[0], names=[NAME_ONE]), pc.add(ALPHA[1], names=[NAME_ONE])
    pc.sync()
    queue = pc.candidates()["send"]["batches"]
    assert [len(b["items"]) for b in queue] == [2]
    assert_absent(json.dumps(queue).encode("utf-8"), ALL_TEXTS)  # the queue: addresses and fingerprints
    scan = approvals._scan_store

    def forgotten_meanwhile(store, *args):
        found = scan(store, *args)
        store.forget_fact(one)  # another session forgets it between the reading and the showing
        return found

    monkeypatch.setattr(approvals, "_scan_store", forgotten_meanwhile)
    shown = pc.show()
    assert [f["text"] for f in shown["facts"]] == [ALPHA[1]] and shown["dropped"] == 1
    assert shown["waiting_after"] == 0, "the dropped one does not wait any more"
    (batch,) = pc.rows("SELECT items FROM bridge_batches")
    assert [int(i[1].split(":")[1]) for i in json.loads(batch["items"])] == [two]
    assert_absent(json.dumps(batch).encode("utf-8"), ALL_TEXTS)


# -- resolve ---------------------------------------------------------------------------------------------------------

def test_t_apr_01_approving_writes_no_confirmation_and_keeps_the_origin(pc):
    fact = pc.add(TEXT_A, names=[NAME_ONE], origin="inferred")
    before = pc.rows("SELECT version_id, src_origin, status FROM fact_versions WHERE fact_id = ?", (fact,))
    trust = pc.rows("SELECT trust_score FROM facts WHERE fact_id = ?", (fact,))
    shown = pc.show()
    done = pc.resolve(shown["batch_id"], "all")
    assert done["approved"] == [1]
    (row,) = pc.approvals()
    assert (row["fact_id"], row["decision"], row["decided_by"], row["batch_id"]) == (fact, "send", "local",
                                                                                     shown["batch_id"])
    assert pc.rows("SELECT * FROM fact_confirmations") == []
    assert pc.rows("SELECT version_id, src_origin, status FROM fact_versions WHERE fact_id = ?", (fact,)) == before
    assert before[0]["src_origin"] == "inferred"
    assert pc.rows("SELECT trust_score FROM facts WHERE fact_id = ?", (fact,)) == trust
    report = pc.sync()  # the approved revision is what the next run sends
    assert report.code == "ok" and report.results.get("added") == 1
    assert pc.candidates()["send"]["pending"] == 0


def test_t_apr_02_all_but_after_the_candidates_changed_applies_to_the_stored_items(pc):
    a = [pc.add(t, names=[NAME_ONE]) for t in ALPHA[:3]]
    shown = pc.show()
    assert [f["n"] for f in shown["facts"]] == [1, 2, 3]
    b = [pc.add(t, names=[NAME_TWO]) for t in BETA]  # a bigger topic now: a batch built again would be this one
    assert pc.candidates()["send"]["batches"][0]["items"][0][1].endswith(f":{b[0]}")
    done = pc.resolve(shown["batch_id"], "all_but", but=[2])
    assert (done["approved"], done["excluded"]) == ([1, 3], [2])
    assert [(r["fact_id"], r["decision"]) for r in pc.approvals()] == [(a[0], "send"), (a[1], "exclude"),
                                                                      (a[2], "send")]
    assert pc.candidates()["send"]["pending"] == 4, "the new facts still wait; the excluded one does not"
    with pytest.raises(Exception) as refused:
        pc.resolve(shown["batch_id"], "all")
    assert refused.value.code == "resolved"


def test_t_apr_03_an_item_changed_after_showing_is_neither_approved_nor_excluded_and_asked_again(pc):
    one, two = pc.add(TEXT_A, names=[NAME_ONE]), pc.add(TEXT_C, names=[NAME_ONE])
    shown = pc.show()
    pc.store(lambda s: s.change_fact(one, TEXT_B))
    done = pc.resolve(shown["batch_id"], "none")
    assert (done["changed_since_approval"], done["excluded"], done["approved"]) == ([1], [2], [])
    assert [(r["fact_id"], r["decision"]) for r in pc.approvals()] == [(two, "exclude")]
    again = pc.show()
    assert [f["text"] for f in again["facts"]] == [TEXT_B], "the new revision is a new question"
    done = pc.resolve(again["batch_id"], "all")
    assert done["approved"] == [1] and pc.approvals()[0]["fact_id"] == one


def test_never_such_adds_a_rule_from_the_batch_and_its_facts_stop_waiting(pc):
    pc.add(ALPHA[0], names=[NAME_ONE])
    pc.add(ALPHA[1], names=[NAME_ONE])
    pc.add(BETA[0], category="work")
    shown = pc.show()
    done = pc.resolve(shown["batch_id"], "never", never="entity", value=NAME_ONE)
    assert done["rule"]["kind"] == "exclude_entity" and pc.approvals() == []
    (rule,) = pc.rows("SELECT direction, kind, from_batch FROM bridge_rules")
    assert rule == {"direction": "holomem->hermes", "kind": "exclude_entity", "from_batch": shown["batch_id"]}
    assert pc.candidates()["send"]["pending"] == 1


def test_resolve_from_the_command_line(pc):
    pc.add(ALPHA[0], names=[NAME_ONE])
    pc.add(ALPHA[1], names=[NAME_ONE])
    code, out, err = cli("show", PAIR)
    shown = json.loads(out)
    assert code == 0 and err == b"" and [f["text"] for f in shown["facts"]] == ALPHA[:2]
    code, out, _ = cli("resolve", PAIR, shown["batch_id"], "all_but", "1")
    assert code == 0 and (json.loads(out)["approved"], json.loads(out)["excluded"]) == ([2], [1])
    assert_absent(out, ALL_TEXTS)
    assert cli("resolve", PAIR, shown["batch_id"], "all")[:2] == (2, b"pair p1: resolved\n")
    assert cli("resolve", PAIR, "f" * 32, "all")[:2] == (2, b"pair p1: unknown_batch\n")


# -- move (13) -------------------------------------------------------------------------------------------------------

@pytest.fixture
def w(home):
    world = World(home, main=True)
    with world.store("main") as s:
        s.add_fact(TEXT_K)
    yield world
    world.assert_clean()


def _later(days: float) -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=days)


def test_an_inbox_fact_is_offered_for_moving_only_after_the_pairs_delay(w):
    from holomem.bridge import approvals
    from holomem.bridge.journal import Journal

    w.linked(TEXT_A)
    assert approvals.candidates(PAIR)["move"] == {"pending": 0, "held": 1, "batches": []}
    assert approvals.show(PAIR, "move", now=_later(6.9))["batch_id"] is None
    found = approvals.candidates(PAIR, now=_later(7.01))["move"]
    assert (found["pending"], found["held"], len(found["batches"])) == (1, 0, 1)
    with Journal(w.journal_path) as j:  # the pair's own setting
        j.set_pair(move_after_days=2)
    assert approvals.candidates(PAIR, now=_later(2.01))["move"]["pending"] == 1
    assert approvals.candidates(PAIR, now=_later(1.9))["move"]["pending"] == 0
    assert approvals.candidates(PAIR, now=_later(30))["send"]["pending"] == 0, "the inbox sends nothing"


def test_a_resolved_move_batch_is_moved_by_the_next_sync(w):
    from holomem.bridge import approvals

    _a, b1 = w.linked(TEXT_A)
    _c, b2 = w.linked(TEXT_C)
    shown = approvals.show(PAIR, "move", now=_later(8))
    assert [f["text"] for f in shown["facts"]] == [TEXT_A, TEXT_C] and "notice" in shown
    done = approvals.resolve(PAIR, shown["batch_id"], "all_but", but=[2])
    assert (done["approved"], done["excluded"]) == ([1], [2])
    decisions = w.rows("inbox", "SELECT fact_id, decision, decided_by FROM bridge_approvals ORDER BY fact_id")
    assert decisions == [{"fact_id": b1, "decision": "move", "decided_by": "local"},
                         {"fact_id": b2, "decision": "exclude", "decided_by": "local"}]
    report = w.sync()
    assert report.code == "ok", report.text()
    assert [r["content"] for r in w.rows("main", "SELECT content FROM facts ORDER BY fact_id")] == [TEXT_K, TEXT_A]
    assert w.head("inbox", b1)["status"] == "forgotten" and w.head("inbox", b2)["status"] == "current"
    assert approvals.candidates(PAIR, now=_later(30))["move"]["pending"] == 0, "the kept one is not asked again"
    w.reports.append(json.dumps(done))


def test_a_pair_without_a_main_store_asks_nothing_about_moving(home):
    from holomem.bridge import approvals

    world = World(home)
    world.linked(TEXT_A)
    assert approvals.candidates(PAIR, now=_later(30))["move"]["pending"] == 0
    assert approvals.show(PAIR, "move", now=_later(30))["batch_id"] is None


def test_move_after_days_is_checked_when_the_pair_is_made(home):
    from holomem.bridge.orchestrator import PairError, create_pair

    stores = [{"label": "src", "side": "hermes", "role": "source", "path": str(home / "s.db"),
               "endpoint": {"local": ["x"]}}, {"label": "inbox", "side": "holomem", "role": "receiver"}]
    for bad in (-1, "7", 2.5, True):
        with pytest.raises(PairError) as refused:
            create_pair("p2", stores, ["hermes->holomem"], move_after_days=bad)
        assert refused.value.code == "bad_move_after_days"
