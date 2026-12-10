"""The store side of the fact bridge `bridge/1` (docs/bridge.md), phase F1: the store's identity (`identify`), the
bridge tables, receipts, `begin_run`, `lookup` and the operations `add` and `link`.

Additive only (docs/bridge.md 2.6): nothing here runs when a store is opened. The tables, their triggers and the
identity are created by `identify`, the first contact; read paths (`lookup`, `header`, `read_store_id`) write
nothing, not even DDL (2.7). A release that knows nothing of the bridge opens a store that has them as before, and the
triggers are in the file, so a forget by any writer — an older release's included — marks the receipts of the fact
and drops its approvals in its own transaction (T-RCP-02, T-FGT-09).

No fact text leaves the store through this module except inside an operation's own write: receipts, approvals and
answers hold codes, ids, version ids and keyed hashes (docs/bridge.md 14).

The wire (JSON parsing, header fields, exit codes) is phase F2: here a request arrives as checked Python values.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import secrets
import sqlite3
from pathlib import Path

STORE_ID_KEY = "bridge_store_id"
STORE_ID_NONE = "store_id: none (not used by the bridge yet)"
TARGET_FORGOTTEN = "target_forgotten"
WRITE_KINDS = ("begin_run", "add", "link")  # F1; the other kinds of docs/bridge.md 8.3 come with F2

# docs/bridge.md 3.4, 5.1, 5.2, 5.4, 8.4. One statement each: executescript would commit the transaction they run in.
_DDL = (
    """CREATE TABLE IF NOT EXISTS bridge_receipts (
    op_id                 TEXT PRIMARY KEY,
    pair                  TEXT NOT NULL,
    generation            INTEGER NOT NULL,
    kind                  TEXT NOT NULL,
    src_side              TEXT NOT NULL,
    src_base              TEXT NOT NULL,
    src_fact_id           INTEGER,
    src_version_id        INTEGER,
    dst_base              TEXT NOT NULL,
    target_fact_id        INTEGER,
    target_version_before INTEGER,
    target_version_after  INTEGER,
    target_fp_after       TEXT,
    target_status_after   TEXT,
    target_digest_after   TEXT,
    target_group_after    TEXT,
    peer                  TEXT,
    result                TEXT NOT NULL,
    flags                 TEXT NOT NULL DEFAULT '',
    at                    TEXT NOT NULL
)""",
    "CREATE INDEX IF NOT EXISTS idx_bridge_receipts_target ON bridge_receipts(dst_base, target_fact_id)",
    """CREATE TABLE IF NOT EXISTS bridge_approvals (
    pair        TEXT NOT NULL,
    fact_id     INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    batch_id    TEXT,
    decision    TEXT NOT NULL,
    decided_at  TEXT NOT NULL,
    decided_by  TEXT NOT NULL,
    PRIMARY KEY (pair, fact_id, fingerprint, decision)
)""",
    """CREATE TABLE IF NOT EXISTS bridge_batches (
    batch_id  TEXT PRIMARY KEY,
    pair      TEXT NOT NULL,
    purpose   TEXT NOT NULL,
    items     TEXT NOT NULL,
    shown_at  TEXT NOT NULL,
    state     TEXT NOT NULL DEFAULT 'open'
)""",
    """CREATE TABLE IF NOT EXISTS bridge_rules (
    pair       TEXT NOT NULL,
    direction  TEXT NOT NULL,
    kind       TEXT NOT NULL,
    value_key  TEXT NOT NULL,
    added_at   TEXT NOT NULL,
    from_batch TEXT,
    PRIMARY KEY (pair, direction, kind, value_key)
)""",
    # A forget writes the fact's tombstone (insert; update when the id was forgotten before): in that transaction the
    # receipts of the fact get target_forgotten once, other flags kept, and its approvals go.
    *(f"""CREATE TRIGGER IF NOT EXISTS bridge_forgotten_{name} AFTER {event} ON forgotten BEGIN
    DELETE FROM bridge_approvals WHERE fact_id = new.fact_id;
    UPDATE bridge_receipts
       SET flags = CASE WHEN flags = '' THEN '{TARGET_FORGOTTEN}' ELSE flags || ',{TARGET_FORGOTTEN}' END
     WHERE dst_base = (SELECT value FROM meta WHERE key = '{STORE_ID_KEY}') AND target_fact_id = new.fact_id
       AND instr(',' || flags || ',', ',{TARGET_FORGOTTEN},') = 0;
END""" for name, event in (("ai", "INSERT"), ("au", "UPDATE"))),
)
_RECEIPT_COLUMNS = ("op_id", "pair", "generation", "kind", "src_side", "src_base", "src_fact_id", "src_version_id",
                    "dst_base", "target_fact_id", "target_version_before", "target_version_after", "target_fp_after",
                    "target_status_after", "target_digest_after", "target_group_after", "peer", "result", "flags", "at")


# -- hashes (docs/bridge.md 4.2, 8.5) ----------------------------------------------------------------------------------

def ser(value) -> bytes:
    """The exact bytes every hash of the specification is taken over (4.2)."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _sorted_keywords(words) -> list[str]:
    return sorted(words, key=lambda s: (s.casefold(), s))


def _fp_key(tombstone_key: bytes) -> bytes:
    return hmac.new(tombstone_key, b"bridge-fingerprint/1", hashlib.sha256).digest()


def canonical(rev: dict, entity_keys) -> bytes:
    return ser(["rev/1", rev["content"], rev["category"], rev["tags"], _sorted_keywords(rev["keywords"]),
                sorted(entity_keys), rev["origin"], rev["valid_from"], rev["valid_to"], bool(rev["valid_to_exact"]),
                rev["status"]])


def fingerprint(tombstone_key: bytes, rev: dict, entity_keys) -> str:
    """The keyed hash of a revision, in the key of the store it was read from: comparable only within that store."""
    return "f1:" + hmac.new(_fp_key(tombstone_key), canonical(rev, entity_keys), hashlib.sha256).hexdigest()


def core_fingerprint(tombstone_key: bytes, rev: dict) -> str:
    """The same without names, origin, dates and status: equal across an `end` (5.2)."""
    data = ser(["core/1", rev["content"], rev["category"], rev["tags"], _sorted_keywords(rev["keywords"])])
    return "c1:" + hmac.new(_fp_key(tombstone_key), data, hashlib.sha256).hexdigest()


def _keyed(pair_key: bytes, items: list) -> str:
    return "op1:" + hmac.new(pair_key, ser(items), hashlib.sha256).hexdigest()


def op_id(pair_key: bytes, generation: int, epoch: int, src_base: str, dst_base: str, src_fact_id: int,
          src_version_id: int, src_fingerprint: str, kind: str, expected_target: str | None) -> str:
    """*epoch*: the header epoch of the run (8.5, revision 3: one transition in two runs gets two ids);
    expected_target: None for add and promote_add; "<dst_base>:<target>@<version_id>|<fingerprint or digest>"."""
    return _keyed(pair_key, ["bridge-op/2", generation, epoch, src_base, dst_base, src_fact_id, src_version_id,
                             src_fingerprint, kind, expected_target])


def run_op_id(pair_key: bytes, generation: int, base_id: str, epoch_set: int) -> str:
    """The op_id of begin_run: *epoch_set* is the epoch it sets (expect_epoch + 1)."""
    return _keyed(pair_key, ["bridge-run/1", generation, base_id, epoch_set])


# -- identity and the per-pair header (docs/bridge.md 3.1, 8.2, 10) ---------------------------------------------------

def read_store_id(db_path: "str | Path") -> str | None:
    """The store's base_id, read without writing anything (SQLite mode=ro): None for a store the bridge never wrote
    to. For `check` and every other read-only command (T-ID-01)."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        row = con.execute("SELECT value FROM meta WHERE key = ?", (STORE_ID_KEY,)).fetchone()
    finally:
        con.close()
    return row[0] if row else None


def store_id_line(db_path: "str | Path") -> str:
    found = read_store_id(db_path)
    return STORE_ID_NONE if found is None else f"store_id: {found}"


def _meta(store, key: str) -> str | None:
    rows = store.read("SELECT value FROM meta WHERE key = ?", (key,))
    return rows[0][0] if rows else None


def _receipts_ready(store) -> bool:
    return bool(store.read("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'bridge_receipts'"))


@contextlib.contextmanager
def _one_snapshot(store):
    """Every read in the block sees one state of the file: a read transaction (or the write transaction it runs in),
    so another process's write between two reads cannot mix two versions into one answer."""
    with store._lock:
        if store._conn.in_transaction:
            yield
            return
        store._conn.execute("BEGIN")
        try:
            yield
        finally:
            if store._conn.in_transaction:
                store._conn.execute("ROLLBACK")


def _key(store) -> bytes:
    """The store's tombstone key, read only: a read path must not create it (2.7). A store without one has no history
    yet, and nothing of the bridge to read."""
    value = _meta(store, "tombstone_key")
    if value is None:
        from .engine.history import HistoryUnavailable

        raise HistoryUnavailable("this store has no history yet")
    return bytes.fromhex(value)


def _digest(store, text: str) -> str:
    """The store's digest of *text* (4.3), as its tombstones are written, without creating the key."""
    from .engine.history import normalize

    return hmac.new(_key(store), normalize(text).encode("utf-8"), hashlib.sha256).hexdigest()


def header(store, pair: str) -> dict:
    """Read only: base_id (None before identify), epoch and generation of *pair* (0 for a store that never took part)
    and last_op, the newest receipt of the pair here (None)."""
    with _one_snapshot(store):
        return _header(store, pair)


def _header(store, pair: str) -> dict:
    last = None
    if _receipts_ready(store):
        rows = store.read("SELECT op_id FROM bridge_receipts WHERE pair = ? ORDER BY rowid DESC LIMIT 1", (pair,))
        last = rows[0][0] if rows else None
    return {"base_id": _meta(store, STORE_ID_KEY), "epoch": int(_meta(store, f"bridge_epoch:{pair}") or 0),
            "generation": int(_meta(store, f"bridge_generation:{pair}") or 0), "last_op": last}


def identify(store, pair: str) -> dict:
    """The first contact with a store (3.1): the bridge tables and the base_id, in one transaction, INSERT OR IGNORE —
    a repeat, or two first contacts at once, give the same value. No op_id, no receipt. Answers header()."""
    store.require_history()
    with store._lock:
        with store._tx():
            for statement in _DDL:
                store._write(statement)
            store._write("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)", (STORE_ID_KEY, secrets.token_hex(16)))
        return header(store, pair)


# -- the target's state ----------------------------------------------------------------------------------------------

def revision_of(store, fact_id: int, head=None) -> tuple[dict, list[str]] | None:
    """(revision, entity keys) of the fact's head — current or ended — as docs/bridge.md 4.1 transfers it; None for
    a fact that has no such head (forgotten, merged into another). *head*: the head row already read."""
    from .engine.entity_names import entity_key
    from .tools import split_tags

    head = store._head_version(fact_id) if head is None else head
    if head is None or head["status"] not in ("current", "ended"):
        return None
    names: list[tuple[str, str]] = []
    if head["status"] == "current":  # holomem keeps no names of an ended fact (its links left with it; 4.1)
        names = sorted((r["name_key"] or entity_key(r["name"]), r["name"]) for r in store.read(
            "SELECT e.name, e.name_key FROM fact_entities fe JOIN entities e ON e.entity_id = fe.entity_id "
            "WHERE fe.fact_id = ?", (fact_id,)))
    plain, words = split_tags(head["tags"])
    rev = {"content": head["content"], "category": head["category"] or "general", "tags": plain, "keywords": words,
           "entities": [name for _, name in names], "origin": head["src_origin"] or None,
           "valid_from": head["valid_from"], "valid_to": head["valid_to"],
           "valid_to_exact": bool(head["valid_to_exact"]), "status": head["status"]}
    return rev, [key for key, _ in names]


def state(store, fact_id: int, *, digests: bool = False) -> dict:
    """Where a fact of this store stands now (8.2): version, this store's fingerprint, status, digest of its text and
    the ids merged into it; merged (with `into`), forgotten (with its tombstone `digests` when asked), or unknown."""
    head = store._head_version(fact_id)
    if head is None:
        gone = store.read("SELECT digests FROM forgotten WHERE fact_id = ?", (fact_id,))
        if not gone:
            return {"fact_id": fact_id, "status": "unknown"}
        found = {"fact_id": fact_id, "status": "forgotten"}
        if digests:
            found["digests"] = json.loads(gone[0][0] or "[]")
        return found
    if head["status"] == "merged":
        into = store.merge_target(fact_id)
        found = {"fact_id": fact_id, "status": "merged"}
        if into is not None:
            found["into"] = f"{_meta(store, STORE_ID_KEY)}:{int(into['into_fact_id'])}"
        return found
    rev, keys = revision_of(store, fact_id, head)
    return {"fact_id": fact_id, "version_id": int(head["version_id"]),
            "fingerprint": fingerprint(_key(store), rev, keys), "status": head["status"],
            "digest": _digest(store, head["content"]), "group": sorted(store._merge_group(fact_id))}


def compare(store, fact_id: int, rev: dict) -> str:
    """`same`: this store's fingerprint of *rev*, with the target's own names, equals the target's; `same_core`: only
    the core fingerprints are equal; `different` otherwise, and for a target without a revision (8.2)."""
    own = revision_of(store, fact_id)
    if own is None:
        return "different"
    mine, keys = own
    key = _key(store)
    if fingerprint(key, {**rev, "entities": mine["entities"]}, keys) == fingerprint(key, mine, keys):
        return "same"
    return "same_core" if core_fingerprint(key, rev) == core_fingerprint(key, mine) else "different"


def lookup(store, items: list[dict]) -> list[dict]:
    """Read only (8.2): `{op_id}` → the receipt's kind, result and target after the operation (None: no receipt) and
    the target now; `{target}` → its state; `{target, compare}` → also the comparison with the revision. All items
    are read in one snapshot."""
    with _one_snapshot(store):
        return [_lookup_item(store, item) for item in items]


def _lookup_item(store, item: dict) -> dict:
    if "op_id" in item:
        found = _receipt(store, item["op_id"])
        answer: dict = {"op_id": item["op_id"], "receipt": None}
        if found is not None:
            answer["receipt"] = {"kind": found["kind"], "result": found["result"]}
            if found["target_fact_id"] is not None:
                answer["receipt"]["target"] = _snapshot(found)
                answer["target_now"] = state(store, int(found["target_fact_id"]))
        return answer
    target = int(item["target"])
    answer = {"target": target, "state": state(store, target, digests=True)}
    if "compare" in item:
        answer["compare"] = compare(store, target, item["compare"])
    return answer


def _receipt(store, op_id_: str) -> dict | None:
    if not _receipts_ready(store):
        return None
    found = store.read(f"SELECT {', '.join(_RECEIPT_COLUMNS)} FROM bridge_receipts WHERE op_id = ?", (op_id_,))
    return dict(found[0]) if found else None


def _snapshot(receipt: dict) -> dict:
    """The target as the operation left it (the receipt's *_after columns): the agreed state after a lost answer."""
    group = receipt["target_group_after"]
    snap = {"fact_id": receipt["target_fact_id"], "version_id": receipt["target_version_after"],
            "fingerprint": receipt["target_fp_after"], "status": receipt["target_status_after"],
            "digest": receipt["target_digest_after"], "group": None if group is None else json.loads(group)}
    return {k: v for k, v in snap.items() if v is not None}


def _address(value: str) -> tuple[str, int, int]:
    """"<base_id>:<fact_id>@<version_id>" -> its parts."""
    base, _, rest = value.partition(":")
    fact, _, version = rest.partition("@")
    return base, int(fact), int(version)


# -- apply (docs/bridge.md 8.3, 10.2) -----------------------------------------------------------------------------------

class Receiver:
    """Applies the operations of one `apply` request (its header: pair, generation, epoch, src_side, dst_base) to
    this store. Each operation runs in its own write transaction with its receipt; before its own guards it checks,
    in order: dst_base is this store, a receipt of its op_id (a repeat writes nothing and answers then and now), the
    generation, the epoch (8.3; begin_run: 10.2)."""

    def __init__(self, store, *, pair: str, generation: int, epoch: int, src_side: str, dst_base: str):
        self.store, self.pair, self.generation, self.epoch = store, pair, generation, epoch
        self.src_side, self.dst_base = src_side, dst_base

    def receipt(self, op_id_: str) -> dict | None:
        return _receipt(self.store, op_id_)

    def apply(self, op: dict) -> dict:
        kind, oid = op["kind"], op["op_id"]
        if kind not in WRITE_KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        store = self.store
        with store._lock:
            if _meta(store, STORE_ID_KEY) != self.dst_base:  # before any write: another file is not written to
                return {"op_id": oid, "result": "wrong_store"}
            if kind != "begin_run":
                store.require_history()
            with store._tx():
                found = self.receipt(oid)
                if found is not None:
                    return self._repeat(found)
                head = _header(store, self.pair)
                if kind == "begin_run":
                    return self._begin_run(op, head)
                if self.generation != head["generation"]:
                    return {"op_id": oid, "result": "wrong_generation"}
                if self.epoch != head["epoch"]:
                    return {"op_id": oid, "result": "epoch_mismatch", "epoch": head["epoch"]}
                # Only now, allowed to write and in the operation's own transaction: a text an older release changed
                # in place becomes its version, so `link` compares the head the store's `expecting` would and `add`
                # finds the text it replaced as a past version (review of PR #15). A repeat, a refused run or another
                # store are not written to at all (8.3, 8.5, 3.1).
                store._reconcile_history()
                result, target, before = self._add(op) if kind == "add" else self._link(op)
                now = state(store, target) if target is not None else None
                self._write_receipt(op, result, target, before, now)
        answer: dict = {"op_id": oid, "result": result}
        if now is not None:
            answer["target"] = now
        return answer

    def _write_receipt(self, op: dict, result: str, target: int | None, before: int | None, now: dict | None,
                       *, src: tuple | None = None) -> None:
        store, now = self.store, now or {}
        src_base, src_fact, src_version = src or _address(op["src"])
        group = now.get("group")
        store._write(
            f"INSERT INTO bridge_receipts ({', '.join(_RECEIPT_COLUMNS)}) VALUES "
            f"({', '.join('?' * len(_RECEIPT_COLUMNS))})",
            (op["op_id"], self.pair, self.generation, op["kind"], self.src_side, src_base, src_fact, src_version,
             self.dst_base, target, before, now.get("version_id"), now.get("fingerprint"), now.get("status"),
             now.get("digest"), None if group is None else json.dumps(group), None, result, "", store._now()))

    def _begin_run(self, op: dict, head: dict) -> dict:
        """10.2, after the repeat: generation (lower refused, higher recorded), last operation (missing receipt:
        rolled_back), epoch (≠ expect_epoch: epoch_mismatch with the store's). Then the epoch is raised by one."""
        oid, store = op["op_id"], self.store
        if self.generation < head["generation"]:
            return {"op_id": oid, "result": "wrong_generation"}
        last = self.receipt(op["last_op"]) if op.get("last_op") is not None else None
        if op.get("last_op") is not None and (last is None or last["pair"] != self.pair):  # this pair's own receipt
            return {"op_id": oid, "result": "rolled_back"}
        if head["epoch"] != op["expect_epoch"]:
            return {"op_id": oid, "result": "epoch_mismatch", "epoch": head["epoch"]}
        epoch = head["epoch"] + 1
        for key, value in ((f"bridge_epoch:{self.pair}", epoch), (f"bridge_generation:{self.pair}", self.generation)):
            store._write("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = "
                         "excluded.value", (key, str(value)))
        self._write_receipt(op, "epoch", None, None, None, src=(self.dst_base, None, None))
        return {"op_id": oid, "result": "epoch", "epoch": epoch, "generation": self.generation}

    def _add(self, op: dict) -> tuple[str, int | None, int | None]:
        """A new fact from the revision, through the store's own write path, with every guard of 8.3 checked in the
        operation's transaction; a refusal writes nothing but the receipt."""
        from .engine.screen import _fact_problem
        from .tools import _PERSON, join_tags, keywords, write_problem

        from .engine.history import parse_day

        store, rev = self.store, op["revision"]
        content = (rev.get("content") or "").strip()
        if not content:
            raise ValueError("a revision needs its text")
        end = None
        if rev.get("status", "current") == "ended":  # an approved fact that ended before it was first sent
            end = parse_day(rev.get("valid_to"), field="valid_to", today=store.today())
            start = parse_day(rev.get("valid_from"), field="valid_from", today=store.today())
            exact = bool(rev.get("valid_to_exact", True))
            # end without a date on a fact that started that day: valid_to = valid_from, not exact (end_fact)
            if end is None or (start and (end < start or (end == start and exact))):
                raise ValueError("an ended revision needs a valid_to after its valid_from")
        elif rev.get("status", "current") != "current":
            raise ValueError("a revision is current or ended")
        existing = store._one("SELECT fact_id FROM facts WHERE content = ?", (content,))
        if existing is not None:  # the same text is a current fact here: the orchestrator links it
            fact_id = int(existing["fact_id"])
            return "exists", fact_id, int(store._head_version(fact_id)["version_id"])
        if store.forgotten_match(content) is not None:
            return "forgotten_here", None, None
        if store.past_version(content, statuses=("changed", "ended", "corrected")) is not None:
            return "past_version_here", None, None
        if store.merged_match(content) is not None:
            return "merged_here", None, None
        origin = rev.get("origin") or None
        words = keywords(rev.get("keywords") or [])
        if write_problem(content, person=origin in _PERSON) or (words and _fact_problem(", ".join(words))):
            return "screened", None, None  # no reason: it may quote the text
        fact_id, created = store.add_fact_status(
            content, category=rev.get("category") or "general", tags=join_tags(rev.get("tags") or "", words),
            entities=[e for e in rev.get("entities") or [] if isinstance(e, str)], valid_from=rev.get("valid_from"),
            trust=store.start_trust(origin),
            source={"via": "bridge", "platform": self.src_side, "session_id": op["op_id"], "origin": origin or ""})
        if not created:  # checked above in this transaction: cannot happen
            raise RuntimeError("bridge add found the text it had just not found")
        if end is not None:  # closed as the source closed it, in the same transaction (end_fact's own step)
            store._end(store._one("SELECT * FROM facts WHERE fact_id = ?", (fact_id,)), store._current_version(fact_id),
                       end, bool(rev.get("valid_to_exact", True)))
        return "added", fact_id, None

    def _link(self, op: dict) -> tuple[str, int | None, int | None]:
        """No write but the receipt: the target is named as the copy of the source's fact (kind=foreign). First the
        whole `expect` (8.6): the head's version id, as the store's `expecting` compares it (history reconciled in
        the operation's transaction, after the run's checks), then fingerprint and status; a target gone or merged is not in it either: `changed_since`
        with its state. Then the text, exactly: `not_same_text`. No confirmation, no names, no new version."""
        store, target, expect = self.store, int(op["target"]), op["expect"]
        head = store._head_version(target)
        before = int(head["version_id"]) if head is not None else None
        now = state(store, target)
        seen = (int(expect["fact_id"]), int(expect["version_id"]), expect["fingerprint"], expect["status"])
        if seen != (target, now.get("version_id"), now.get("fingerprint"), now.get("status")):
            return "changed_since", target, before
        if head["content"] != op["revision"].get("content"):
            return "not_same_text", target, before
        return "linked", target, before

    def _repeat(self, found: dict) -> dict:
        then: dict = {"result": found["result"]}
        answer: dict = {"op_id": found["op_id"], "result": "repeat", "then": then}
        if found["target_fact_id"] is not None:
            then["target"] = _snapshot(found)
            answer["target"] = state(self.store, int(found["target_fact_id"]))
        elif found["kind"] == "begin_run":  # the generation it ran in, and where the store stands now (the epoch it
            head = _header(self.store, self.pair)  # set is in its op_id, which the orchestrator made)
            then["generation"] = found["generation"]
            answer["now"] = {"epoch": head["epoch"], "generation": head["generation"]}
        return answer
