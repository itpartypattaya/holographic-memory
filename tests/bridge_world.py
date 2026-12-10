"""A pair of two holomem stores for the orchestrator's tests (docs/bridge.md 9-12): the source labelled `hermes`
(direction hermes->holomem), the receiver holomem's inbox `<home>/bridge/p1/inbox.db`.

Most runs reach the endpoints in this process through `call`, an adapter with the endpoint's own bytes-in / bytes-out
contract (`holomem.bridge.endpoint.answer`): the request is serialised as the transport sends it, the answer parsed
from bytes. Hooks see each request before it is answered and may change the world (a restore, an edit) or lose the
answer ("lose": applied, then no answer) or the request ("drop": not applied, no answer) — the two halves of a
`transport_failed`. A test that needs the real endpoint process passes `call=None` (transport.Local).
"""
from __future__ import annotations

import contextlib
import json
import shutil
import sys
from pathlib import Path

PAIR = "p1"
TEXT_A = "Marker 1a1a: the test router sits in room B."
TEXT_B = "Marker 2b2b: the test router moved to room C."
TEXT_C = "Marker 3c3c: the test router moved to room D."
LOCAL = "Marker 4d4d: the test router moved to room E."
TEXT_CYR = "Маркер 5e5e: тестовый сканер стоит в комнате Ж."
TEXT_K = "Marker 6f6f: the test printer is on floor 2."
TEXTS = (TEXT_A, TEXT_B, TEXT_C, LOCAL, TEXT_CYR, TEXT_K)


def assert_absent(blob: bytes, texts=TEXTS) -> None:
    """No fact text in *blob*: UTF-8, the console's code pages (14)."""
    for text in texts:
        for encoding in ("utf-8", "cp866", "cp1251"):
            try:
                needle = text.encode(encoding)
            except UnicodeEncodeError:
                continue
            assert needle not in blob, text


class World:
    def __init__(self, tmp: Path, *, two_sources: bool = False, inbox_first: bool = False, main: bool = False):
        from holomem.bridge.orchestrator import create_pair
        from holomem.engine.home import home

        self.tmp = tmp
        self.paths = {"src": tmp / "src" / "memory_store.db", "inbox": home() / "bridge" / PAIR / "inbox.db"}
        if two_sources:
            self.paths["src2"] = tmp / "src2" / "memory_store.db"
        if main:  # holomem's own store, where the inbox's facts are moved on (13)
            self.paths["main"] = home() / "memory_store.db"
        for label in self.paths:
            if label != "inbox" or inbox_first:
                with self.store(label) as s:
                    if label == "inbox":  # an inbox is the receiver before it holds a fact (8.8, T-ID-08)
                        from holomem.bridge_store import identify

                        identify(s, PAIR, create=True)
        stores = [{"label": label, "side": "hermes", "role": "source", "path": str(path),
                   "endpoint": {"local": [sys.executable, "-m", "holomem", "bridge", "endpoint", "--db", str(path)]}}
                  for label, path in self.paths.items() if label not in ("inbox", "main")]
        stores.append({"label": "inbox", "side": "holomem", "role": "receiver", "path": str(self.paths["inbox"])})
        if main:
            stores.append({"label": "main", "side": "holomem", "role": "main"})
        self.journal_path = create_pair(PAIR, stores, ["hermes->holomem"])
        self.hooks: list = []
        self.requests: list[tuple[str, dict]] = []  # (store label, request) — the pipe: may hold text
        self.reports: list[str] = []

    # -- the stores ----------------------------------------------------------------------------------------------

    @contextlib.contextmanager
    def store(self, label: str):
        """The store opened as its agent opens it (the machine's time zone), closed after."""
        from holomem.engine.store import MemoryStore
        from holomem.memory import LocalTime

        if label == "inbox":  # opened as only the endpoint opens it: quarantined, no vectors (12.5)
            from holomem.bridge.endpoint import _quarantined

            store = _quarantined()(self.paths[label], tz=LocalTime())
        else:
            store = MemoryStore(self.paths[label], tz=LocalTime())
        try:
            yield store
        finally:
            store.close()
            MemoryStore.release_all_under(self.paths[label].parent)

    def add(self, text: str, label: str = "src", *, approve: bool = True) -> int:
        with self.store(label) as s:
            fact = s.add_fact(text)
            if approve:
                self.approve(s, fact)
        return fact

    @staticmethod
    def approve(store, fact: int, decision: str = "send") -> str:
        from holomem.bridge_store import record_approval, state

        fp = state(store, fact)["fingerprint"]
        record_approval(store, PAIR, fact, fp, decision)
        return fp

    def edit(self, label: str, how: str, fact: int, text: str | None = None, *, approve: bool = False):
        """change / correct / end / revert / forget / resume (a change of an ended fact), as the agent does them."""
        with self.store(label) as s:
            if how in ("change", "resume"):
                s.change_fact(fact, text)
            elif how == "correct":
                s.correct_fact(fact, text)
            elif how == "end":
                s.end_fact(fact)
            elif how == "revert":
                s.revert_fact(fact)
            elif how == "forget":
                s.forget_fact(fact)
            else:
                raise ValueError(how)
            if approve:
                self.approve(s, fact)

    def allow_move(self, fact: int) -> str:
        """The owner's "allow moving on" of an inbox copy (5, 13)."""
        from holomem.bridge_store import record_move

        with self.store("inbox") as s:
            return record_move(s, PAIR, fact)

    def rows(self, label: str, sql: str, params=()) -> list[dict]:
        with self.store(label) as s:
            return [dict(r) for r in s.read(sql, params)]

    def text_of(self, label: str, fact: int) -> str | None:
        found = self.rows(label, "SELECT content FROM facts WHERE fact_id = ?", (fact,))
        return found[0]["content"] if found else None

    def head(self, label: str, fact: int) -> dict | None:
        from holomem.bridge_store import state

        with self.store(label) as s:
            return state(s, fact)

    def copy_of(self, label: str) -> bytes:
        from holomem.engine.store import MemoryStore

        MemoryStore.release_all_under(self.paths[label].parent)
        return self.paths[label].read_bytes()

    def restore(self, label: str, data: bytes) -> None:
        """The store's file put back from a copy (a restored backup), its WAL side files gone with it."""
        from holomem.engine.store import MemoryStore

        path = self.paths[label]
        MemoryStore.release_all_under(path.parent)
        for suffix in ("-wal", "-shm"):
            Path(f"{path}{suffix}").unlink(missing_ok=True)
        path.write_bytes(data)

    def replace(self, label: str) -> None:
        """Another store at the same path (a new file, never identified)."""
        from holomem.engine.store import MemoryStore

        path = self.paths[label]
        MemoryStore.release_all_under(path.parent)
        for suffix in ("", "-wal", "-shm"):
            Path(f"{path}{suffix}").unlink(missing_ok=True)
        with self.store(label) as s:
            s.add_fact(TEXT_K)

    # -- runs ----------------------------------------------------------------------------------------------------

    def call(self, store: dict, request: dict):
        """The endpoint in this process, bytes in and bytes out, with the hooks' losses."""
        from holomem.bridge import transport
        from holomem.bridge.endpoint import answer

        raw = json.dumps(request, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        self.requests.append((store["label"], request))
        action = None
        for hook in list(self.hooks):
            action = hook(store["label"], request) or action
        if action == "drop":
            return transport.TransportFailed("timeout")
        status, reply = answer(raw, Path(store["path"]))
        out = json.dumps(reply, ensure_ascii=False).encode("utf-8")
        if action == "lose":
            return transport.TransportFailed("timeout")
        return transport.Answer(status, json.loads(out.decode("utf-8")))

    def orch(self, call="inproc"):
        from holomem.bridge.orchestrator import Orchestrator

        return Orchestrator(PAIR, call=self.call if call == "inproc" else call)

    def sync(self, call="inproc"):
        report = self.orch(call).sync()
        self.reports.append(report.text())
        return report

    def dry_run(self, call="inproc"):
        report = self.orch(call).dry_run()
        self.reports.append(report.text())
        return report

    def status(self) -> str:
        text = self.orch().status()
        self.reports.append(text)
        return text

    def applied(self, since: int = 0) -> list[tuple[str, str]]:
        """(store, kind) of every apply operation sent after request number *since*, begin_run left out."""
        return [(label, o["kind"]) for label, r in self.requests[since:] if r["op"] == "apply" for o in r["ops"]
                if o["kind"] != "begin_run"]

    def ops_sent(self, since: int = 0) -> list[dict]:
        return [o for _label, r in self.requests[since:] if r["op"] == "apply" for o in r["ops"]
                if o["kind"] != "begin_run"]

    def lose(self, kind: str, how: str = "lose") -> None:
        """The answer of the next apply of *kind* is lost (or, with how="drop", the request never arrives)."""
        state = {"done": False}

        def hook(_label, request):
            if not state["done"] and request["op"] == "apply" and request["ops"][0]["kind"] == kind:
                state["done"] = True
                return how
            return None

        self.hooks.append(hook)

    # -- the journal -----------------------------------------------------------------------------------------------

    def journal(self):
        from holomem.bridge.journal import Journal

        return Journal(self.journal_path, readonly=True)

    def links(self) -> list[dict]:
        with self.journal() as j:
            return j.links()

    def link(self) -> dict:
        found = self.links()
        assert len(found) == 1, found
        return found[0]

    def questions(self) -> list[dict]:
        with self.journal() as j:
            return j.questions()

    def pair(self) -> dict:
        with self.journal() as j:
            return j.pair()

    def receipt(self, label: str, op_id: str) -> dict | None:
        found = self.rows(label, "SELECT * FROM bridge_receipts WHERE op_id = ?", (op_id,))
        return found[0] if found else None

    def receipts(self, label: str) -> list[dict]:
        return self.rows(label, "SELECT * FROM bridge_receipts ORDER BY rowid")

    def linked(self, text: str = TEXT_A) -> tuple[int, int]:
        """A fact approved at the source and sent by one run: (source fact, receiver fact)."""
        fact = self.add(text)
        report = self.sync()
        assert report.code == "ok", report.text()
        link = [ln for ln in self.links() if ln["a_fact"] == fact][0]
        return fact, link["b_fact"]

    # -- 14: no text where it may not be -------------------------------------------------------------------------

    def assert_clean(self, *more: bytes) -> None:
        """No fixture text in the journal (its file and side files), the reports, status and dry-run output, the
        receipts of every store, the logs."""
        blobs = [p.read_bytes() for p in self.journal_path.parent.glob("journal.db*")]
        blobs += [text.encode("utf-8") for text in self.reports]
        blobs += [self.orch().status().encode("utf-8")]
        for label, path in self.paths.items():
            if path.exists():
                with contextlib.suppress(Exception):
                    blobs.append(json.dumps(self.receipts(label), ensure_ascii=False).encode("utf-8"))
        for blob in [*blobs, *more]:
            assert_absent(blob)

    def copy_folder(self, label: str) -> Path:
        dst = self.tmp / f"copy-{label}"
        shutil.copytree(self.paths[label].parent, dst)
        return dst
