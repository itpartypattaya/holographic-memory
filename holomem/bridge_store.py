"""The store side of the fact bridge `bridge/1` (docs/bridge.md): the store's identity (`identify`), the bridge tables,
receipts, `begin_run`, `lookup` and the operations `add` and `link` (phase F1); `export`, the receiving role, approvals
and rules of a source, the operations `change`, `correct`, `end`, `resume`, `revert` and `forget`, and the facts an
older release left unsettled (phase F2).

Additive only (docs/bridge.md 2.6): nothing here runs when a store is opened. The tables, their triggers and the
identity are created by `identify`, the first contact; read paths (`lookup`, `header`, `read_store_id`) write
nothing, not even DDL (2.7). A release that knows nothing of the bridge opens a store that has them as before, and the
triggers are in the file, so a forget by any writer — an older release's included — marks the receipts of the fact
and drops its approvals in its own transaction (T-RCP-02, T-FGT-09).

No fact text leaves the store through this module except inside an operation's own write: receipts, approvals and
answers hold codes, ids, version ids and keyed hashes (docs/bridge.md 14).

The wire (JSON parsing, header fields, exit codes) is `holomem.bridge.endpoint`: here a request arrives as checked
Python values.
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
ROLE_RECEIVER = "receiver"
# docs/bridge.md 8.3; promote_add, promote_bind and promote_clear: phase F4 (13)
WRITE_KINDS = ("begin_run", "add", "link", "change", "correct", "end", "resume", "revert", "forget", "promote_add",
               "promote_bind", "promote_clear")
MOVED = "moved"
DECISIONS = ("send", "exclude", "move")
RULE_KINDS = ("exclude_entity", "exclude_category")
DIRECTIONS = ("hermes->holomem", "holomem->hermes")
SIDE = "holomem"
_KW_MARK = "keywords: "  # the same marker as tools._KW_MARK, on both sides (4.1)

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


class SourceOfThePair(ValueError):
    """`identify` with `create: true` on a store that is already a source of the pair (it holds `send` approvals of
    the pair): a source never becomes a receiver (8.8). Nothing was written."""


def identify(store, pair: str, *, create: bool = False) -> dict:
    """The first contact with a store (3.1): the bridge tables and the base_id, in one transaction, INSERT OR IGNORE —
    a repeat, or two first contacts at once, give the same value. No op_id, no receipt. Answers header().
    *create*: the store is the pair's receiving store, and says so from now on (meta `bridge_role:<pair>`, written in
    the same transaction, INSERT OR IGNORE; 8.8): its `export` is refused (`not_a_source`). SourceOfThePair when the
    store holds approvals of the pair."""
    store.require_history()
    with store._lock:
        with store._tx():
            for statement in _DDL:
                store._write(statement)
            if create and store._one("SELECT 1 FROM bridge_approvals WHERE pair = ? AND decision = 'send' LIMIT 1",
                                     (pair,)):  # a source; `move` / `exclude` are the inbox's own (5.2, 8.8)
                raise SourceOfThePair(pair)
            store._write("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)", (STORE_ID_KEY, secrets.token_hex(16)))
            if create:
                store._write("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)", (f"bridge_role:{pair}", ROLE_RECEIVER))
        return header(store, pair)


def role(store, pair: str) -> str | None:
    """`receiver` for the pair's receiving store (identify with create), None otherwise. Read only."""
    return _meta(store, f"bridge_role:{pair}")


# -- the target's state ----------------------------------------------------------------------------------------------

def split_stored_tags(stored: str | None) -> tuple[str, list[str]]:
    """The tags column as stored, split at the keywords marker (4.1): the plain part byte for byte, each keyword as
    written between the commas — no trimming of the plain part, no case folding, no dropping of keywords equal but
    for case, no limit (tools.split_tags normalises them as the tools take them; the bridge carries what is stored,
    T-REV-04)."""
    text = stored or ""
    if text.startswith(_KW_MARK):
        plain, tail = "", text[len(_KW_MARK):]
    else:
        plain, mark, tail = text.rpartition("\n" + _KW_MARK)
        if not mark:
            return text, []
    return plain, [word.strip() for word in tail.split(",") if word.strip()]


def join_stored_tags(tags: str, words: list[str]) -> str:
    """The tags column for a revision: its plain tags as given, then the marker line with its keywords as given
    (split_stored_tags reads them back unchanged; tools.join_tags would trim the plain part)."""
    if not words:
        return tags
    return (tags + "\n" if tags else "") + _KW_MARK + ", ".join(words)


def unsettled(store, fact_id: int) -> bool:
    """A `facts` row its history does not hold yet: no current version, or a text other than the current version's
    (an older release wrote it, 8.8). Only a write transaction settles it (_reconcile_history); a read path says so."""
    with store._lock:
        row = store._one("SELECT content FROM facts WHERE fact_id = ?", (fact_id,))
        if row is None:
            return False
        if not store.history_ready():
            return True
        current = store._current_version(fact_id)
    return current is None or current["content"] != row["content"]


def revision_of(store, fact_id: int, head=None) -> tuple[dict, list[str]] | None:
    """(revision, entity keys) of the fact's head — current or ended — as docs/bridge.md 4.1 transfers it; None for
    a fact that has no such head (forgotten, merged into another). *head*: the head row already read."""
    from .engine.entity_names import entity_key

    head = store._head_version(fact_id) if head is None else head
    if head is None or head["status"] not in ("current", "ended"):
        return None
    names: list[tuple[str, str]] = []
    if head["status"] == "current":  # holomem keeps no names of an ended fact (its links left with it; 4.1)
        names = sorted((r["name_key"] or entity_key(r["name"]), r["name"]) for r in store.read(
            "SELECT e.name, e.name_key FROM fact_entities fe JOIN entities e ON e.entity_id = fe.entity_id "
            "WHERE fe.fact_id = ?", (fact_id,)))
    plain, words = split_stored_tags(head["tags"])
    rev = {"content": head["content"], "category": head["category"] or "general", "tags": plain, "keywords": words,
           "entities": [name for _, name in names], "origin": head["src_origin"] or None,
           "valid_from": head["valid_from"], "valid_to": head["valid_to"],
           "valid_to_exact": bool(head["valid_to_exact"]), "status": head["status"]}
    return rev, [key for key, _ in names]


def state(store, fact_id: int, *, digests: bool = False) -> dict:
    """Where a fact of this store stands now (8.2): version, this store's fingerprint, status, digest of its text and
    the ids merged into it; merged (with `into`), forgotten (with its tombstone `digests` when asked), unknown, or
    unsettled (8.8: no fingerprint, no text)."""
    if unsettled(store, fact_id):
        return {"fact_id": fact_id, "status": "unsettled"}
    head = store._head_version(fact_id)
    if head is None:
        gone = store.read("SELECT digests FROM forgotten WHERE fact_id = ?", (fact_id,))
        if not gone:
            return {"fact_id": fact_id, "status": "unknown"}
        found = {"fact_id": fact_id, "status": "forgotten"}
        if digests:
            found["digests"] = json.loads(gone[0][0] or "[]")
        if _moved(store, fact_id):  # a promote's cleanup, not the owner's forget (13): the store's receipt says so
            found["moved"] = True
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


def _moved(store, fact_id: int) -> bool:
    """The fact left this store by step 3 of a promote: its `promote_clear` receipt carries the flag `moved`, set
    only by the transaction that deleted it (13, T-PRM-02)."""
    return _receipts_ready(store) and bool(store.read(
        "SELECT 1 FROM bridge_receipts WHERE kind = 'promote_clear' AND target_fact_id = ? AND "
        "instr(',' || flags || ',', ',moved,') > 0 LIMIT 1", (fact_id,)))


def compare(store, fact_id: int, rev: dict) -> str:
    """`same`: this store's fingerprint of *rev*, with the target's own names, equals the target's; `same_core`: only
    the core fingerprints are equal; `different` otherwise, and for a target without a revision (8.2), unsettled
    included (8.8)."""
    own = None if unsettled(store, fact_id) else revision_of(store, fact_id)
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


# -- the store as a source: batches, approvals, rules, export (docs/bridge.md 5, 7) -----------------------------------

def _ensure_tables(store) -> None:
    """Inside a write transaction: the bridge tables (not the identity: that is identify's)."""
    for statement in _DDL:
        store._write(statement)


def record_batch(store, pair: str, purpose: str, items: list, *, batch_id: str | None = None) -> str:
    """A batch as it was shown (5.1): `items` [[ordinal, "base_id:fact_id", "f1:…"], …], fixed now. Addresses and
    fingerprints only, never text. Returns its batch_id. For the dream of the sending side (phase F5) and tests."""
    if purpose not in ("send", "move"):
        raise ValueError("purpose is send or move")
    batch_id = batch_id or secrets.token_hex(16)
    with store._lock, store._tx():
        _ensure_tables(store)
        store._write("INSERT INTO bridge_batches (batch_id, pair, purpose, items, shown_at) VALUES (?, ?, ?, ?, ?)",
                     (batch_id, pair, purpose, json.dumps(items), store._now()))
    return batch_id


def record_approval(store, pair: str, fact_id: int, fingerprint_: str, decision: str, *, decided_by: str = "local",
                    batch_id: str | None = None) -> None:
    """The owner's decision on one revision of a fact (5.2): `send`, `exclude` or `move`. Idempotent (one row per
    pair, fact, fingerprint and decision). Who may decide is the caller's to check (5.3)."""
    if decision not in DECISIONS:
        raise ValueError("decision is send, exclude or move")
    with store._lock, store._tx():
        _ensure_tables(store)
        store._write("INSERT OR IGNORE INTO bridge_approvals (pair, fact_id, fingerprint, batch_id, decision, "
                     "decided_at, decided_by) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (pair, int(fact_id), fingerprint_, batch_id, decision, store._now(), decided_by))


def record_move(store, pair: str, fact_id: int, *, decided_by: str = "local", batch_id: str | None = None) -> str:
    """The owner's "allow moving on" (5, 13) for the inbox copy's revision as it is now: a `move` approval of its
    current fingerprint, in the pair's receiving store only (ValueError elsewhere: the main store and a Hermes
    store have no promote). Returns the fingerprint approved. Who may decide is the caller's to check (5.3)."""
    if role(store, pair) != ROLE_RECEIVER:
        raise ValueError("a move approval belongs to the pair's inbox")
    now = state(store, int(fact_id))
    if now["status"] not in ("current", "ended"):
        raise ValueError("only a fact the inbox holds can be moved on")
    record_approval(store, pair, fact_id, now["fingerprint"], "move", decided_by=decided_by, batch_id=batch_id)
    return now["fingerprint"]


def withdraw_approval(store, pair: str, fact_id: int, fingerprint_: str, decision: str = "send") -> None:
    """Take a decision back (5.2: it stops new revisions, never the forget of copies already sent)."""
    with store._lock, store._tx():
        _ensure_tables(store)
        store._write("DELETE FROM bridge_approvals WHERE pair = ? AND fact_id = ? AND fingerprint = ? AND decision = ?",
                     (pair, int(fact_id), fingerprint_, decision))


def add_rule(store, pair: str, direction: str, kind: str, value_key: str, *, from_batch: str | None = None) -> None:
    """A rule of the pair (5.4): `exclude_entity` with the store's entity name key, or `exclude_category` with the
    category, both compared exactly. Idempotent."""
    if direction not in DIRECTIONS or kind not in RULE_KINDS or not isinstance(value_key, str) or not value_key:
        raise ValueError("a rule is a direction, exclude_entity or exclude_category, and a value key")
    with store._lock, store._tx():
        _ensure_tables(store)
        store._write("INSERT OR IGNORE INTO bridge_rules (pair, direction, kind, value_key, added_at, from_batch) "
                     "VALUES (?, ?, ?, ?, ?, ?)", (pair, direction, kind, value_key, store._now(), from_batch))


def _table_ready(store, name: str) -> bool:
    return bool(store.read("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)))


def _decisions(store, pair: str) -> dict[int, dict[str, set[str]]]:
    """{fact_id: {decision: {fingerprint}}} of the pair (none in a store without the table: 2.7)."""
    found: dict[int, dict[str, set[str]]] = {}
    if _table_ready(store, "bridge_approvals"):
        for fact_id, fp, decision in store.read("SELECT fact_id, fingerprint, decision FROM bridge_approvals WHERE "
                                                "pair = ?", (pair,)):
            found.setdefault(int(fact_id), {}).setdefault(decision, set()).add(fp)
    return found


def _rules(store, pair: str, side: str) -> dict[str, set[str]]:
    """{kind: {value_key}} of the rules for what leaves this store: the direction from *side* (5.4)."""
    found: dict[str, set[str]] = {kind: set() for kind in RULE_KINDS}
    if _table_ready(store, "bridge_rules"):
        for kind, value in store.read("SELECT kind, value_key FROM bridge_rules WHERE pair = ? AND direction LIKE ?",
                                      (pair, f"{side}->%")):
            found.setdefault(kind, set()).add(value)
    return found


def _past_fingerprint(store, key: bytes, row) -> str:
    """The fingerprint of a version after the agreed one (7.2 `history_since_agreed`): the revision it is when it
    is the head — an ended version as it ended, any other as current again (a revert makes it current with no end
    date). Names are those of the head only: a closed version keeps no comparable names (4.1)."""
    plain, words = split_stored_tags(row["tags"])
    ended = row["status"] == "ended"
    rev = {"content": row["content"], "category": row["category"] or "general", "tags": plain, "keywords": words,
           "entities": [], "origin": row["src_origin"] or None, "valid_from": row["valid_from"],
           "valid_to": row["valid_to"] if ended else None, "valid_to_exact": bool(row["valid_to_exact"]) if ended
           else True, "status": "ended" if ended else "current"}
    return fingerprint(key, rev, [])


def export(store, pair: str, *, side: str = SIDE, linked: list[dict] = (), candidates: bool = False,
           purpose: str | None = None) -> dict:
    """Read only (7): the header and, for every fact asked for (*linked*, with the agreed state) and, with
    *candidates*, every fact with a `send` approval not linked yet, its status. Facts, approvals, rules and
    tombstones are read in ONE snapshot, and a revision's text is put in the answer only after its fingerprint, the
    approvals and the rules of that snapshot let it out (T-EXP-01): a `send` approval of exactly this fingerprint.
    An end of the agreed revision (the core fingerprint is the agreed one; 5.2) travels without text: its entry
    carries `valid_to` and `valid_to_exact` instead of `revision` — the agreed core fingerprint comes from the
    request, and a caller could read it from `lookup` (7.2 revision 3, T-APR-12).
    *purpose* `promote` (13, the holomem inbox only): the `move` approvals take the place of `send`, and the rules of
    the pair (which are about sending to the other side) do not apply: the text read is the text the owner allowed
    to move on, read in the same snapshot (T-PRM-01)."""
    decision = "move" if purpose == "promote" else "send"
    with _one_snapshot(store):
        head = _header(store, pair)
        decisions = _decisions(store, pair)
        rules = _rules(store, pair, side) if decision == "send" else {kind: set() for kind in RULE_KINDS}
        asked = {int(entry["fact_id"]) for entry in linked}
        wanted = [(int(entry["fact_id"]), entry) for entry in linked]
        if candidates:
            wanted += [(fact_id, None) for fact_id in sorted(decisions)
                       if decisions[fact_id].get(decision) and fact_id not in asked]
        facts = [_export_fact(store, fact_id, agreed, decisions.get(fact_id, {}), rules, decision)
                 for fact_id, agreed in wanted]
    return {**head, "facts": facts}


def _export_fact(store, fact_id: int, agreed: dict | None, decided: dict[str, set[str]], rules: dict,
                 decision: str = "send") -> dict:
    if unsettled(store, fact_id):
        return {"fact_id": fact_id, "status": "unsettled"}
    head = store._head_version(fact_id)
    if head is None or head["status"] == "merged":
        now = state(store, fact_id, digests=True)
        if now["status"] == "merged":
            return {"fact_id": fact_id, "status": "merged_into", **({"into": now["into"]} if "into" in now else {})}
        return now  # forgotten (with its digests) or unknown
    rev, keys = revision_of(store, fact_id, head)
    if (decision == "send" and decided.get("exclude")) or rev["category"] in rules["exclude_category"] or \
            set(keys) & rules["exclude_entity"]:
        return {"fact_id": fact_id, "status": "excluded"}
    key = _key(store)
    fp, core = fingerprint(key, rev, keys), core_fingerprint(key, rev)
    version_id = int(head["version_id"])
    approved = fp in decided.get(decision, set())
    ends_agreed = agreed is not None and rev["status"] == "ended" and core == agreed["agreed_core_fingerprint"]
    if agreed is None and not approved:  # approved, never sent, changed since
        return {"fact_id": fact_id, "status": "changed_since_approval", "version_id": version_id}
    if agreed is not None and fp != agreed["agreed_fingerprint"] and not (approved or ends_agreed):
        return {"fact_id": fact_id, "status": "newer_unapproved", "version_id": version_id}
    entry = {"fact_id": fact_id, "status": rev["status"], "version_id": version_id, "fingerprint": fp,
             "core_fingerprint": core, "digest": _digest(store, rev["content"])}
    if approved and _holds_a_secret(rev):  # stored before the screen knew it, or by another writer: approving a batch
        # does not hand it over, and the receiver's screen would read it too late (7.2)
        entry = {"fact_id": fact_id, "status": "screened", "version_id": version_id}
    elif approved:  # the text only for a revision approved itself (7.2)
        entry["revision"] = rev
    elif ends_agreed:  # an end of the agreed revision: its dates, no text (5.2, T-APR-12)
        entry["valid_to"], entry["valid_to_exact"] = rev["valid_to"], rev["valid_to_exact"]
    if agreed is not None:
        agreed_version = int(agreed["agreed_version"])
        found = store.read("SELECT status FROM fact_versions WHERE fact_id = ? AND version_id = ?",
                           (fact_id, agreed_version))
        entry["agreed_now"] = found[0][0] if found else "gone"
        entry["history_since_agreed"] = [
            {"version_id": int(row["version_id"]), "status": row["status"],
             "fingerprint": fp if int(row["version_id"]) == version_id else _past_fingerprint(store, key, row)}
            for row in store.read("SELECT * FROM fact_versions WHERE fact_id = ? AND version_id > ? ORDER BY "
                                  "version_id", (fact_id, agreed_version))]
    return entry


# -- apply (docs/bridge.md 8.3, 10.2) -----------------------------------------------------------------------------------

def _holds_a_secret(rev: dict) -> bool:
    """Whether a text field of the revision holds a password, a key or a token by the screen of today."""
    from .engine.screen import _secret_in

    return any(_secret_in(t) for t in (rev["content"], rev["tags"] or "", rev["category"], *rev["keywords"], *rev["entities"]))


def _screened(rev: dict) -> bool:
    """The write screen of the plugin's own tools (memory_add / memory_change): the text, as the person's when the
    revision's origin is the person's, and its keywords, tags and category. No reason leaves: it may quote the text."""
    from .engine.screen import _labels_problem
    from .tools import _PERSON, write_problem

    return bool(write_problem(rev["content"], person=rev.get("origin") in _PERSON)
                or _labels_problem(rev.get("keywords") or (), rev.get("tags") or "", rev.get("category") or ""))


def _closed_elsewhere(store, text: str, target: int) -> bool:
    """A closed version (changed, ended, corrected) of a fact other than *target* says exactly *text*, or a merged
    copy's last text that is now such a version of its keep (as past_version reads it)."""
    if store._one("SELECT 1 FROM fact_versions WHERE content = ? AND status IN ('changed', 'ended', 'corrected') "
                  "AND fact_id != ? LIMIT 1", (text, target)):
        return True
    if not store._merges_ready():
        return False
    return store._one("SELECT 1 FROM fact_versions v JOIN fact_merges m ON m.from_fact_id = v.fact_id JOIN fact_versions "
                      "k ON k.version_id = m.into_version_id WHERE v.content = ? AND v.status = 'merged' AND k.status IN "
                      "('changed', 'ended', 'corrected') AND k.fact_id != ? LIMIT 1", (text, target)) is not None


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
                # Only now, allowed to write and in the operation's own transaction: a text an older release
                # changed in place becomes its version, so `link` compares the head the store's `expecting` would
                # and `add` finds the text it replaced as a past version (review of PR #15). A repeat, a refused
                # run or another store are not written to at all (8.3, 8.5, 3.1).
                store._reconcile_history()
                result, target, before, *more = getattr(self, f"_{kind}")(op)
                extra = more[0] if more else {}
                now = state(store, target) if target is not None else None
                self._write_receipt(op, result, target, before, now, peer=extra.get("_peer"),
                                    moved=extra.get("_moved", False))
        answer: dict = {"op_id": oid, "result": result}
        if now is not None:
            answer["target"] = now
        if (kind == "forget" and result in ("forgotten", "already")) or (kind == "promote_clear" and result == MOVED):
            # the file rewrite runs after its transaction (12.4); a forget of a gone fact retries a rewrite another
            # process blocked before (forget_fact's own rule), so the orchestrator's retry learns where it stands
            answer["scrub"] = "done" if store.scrub() else "pending"
        answer.update({k: v for k, v in extra.items() if not k.startswith("_")})
        return answer

    def _write_receipt(self, op: dict, result: str, target: int | None, before: int | None, now: dict | None,
                       *, src: tuple | None = None, peer: str | None = None, moved: bool = False) -> None:
        store, now = self.store, now or {}
        src_base, src_fact, src_version = src or _address(op["src"])
        group = now.get("group")
        # the target gone in this very transaction: its receipt says so like every earlier one (8.4, T-RCP-02)
        flags = ",".join(([TARGET_FORGOTTEN] if now.get("status") == "forgotten" else []) + ([MOVED] if moved else []))
        store._write(
            f"INSERT INTO bridge_receipts ({', '.join(_RECEIPT_COLUMNS)}) VALUES "
            f"({', '.join('?' * len(_RECEIPT_COLUMNS))})",
            (op["op_id"], self.pair, self.generation, op["kind"], self.src_side, src_base, src_fact, src_version,
             self.dst_base, target, before, now.get("version_id"), now.get("fingerprint"), now.get("status"),
             now.get("digest"), None if group is None else json.dumps(group), peer, result, flags, store._now()))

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
        if _screened(rev):
            return "screened", None, None  # no reason: it may quote the text
        fact_id, created = store.add_fact_status(
            content, category=rev.get("category") or "general",
            tags=join_stored_tags(rev.get("tags") or "", list(rev.get("keywords") or [])),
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

    # -- change, correct, resume, end, revert, forget (8.3, 8.6, 12.2) ------------------------------------------------

    def _expected(self, op: dict) -> tuple[int, int | None, str | None]:
        """(target, head version before, refusal): `changed_since` when the target is not in `expect` — all of it,
        version id, fingerprint and status (8.6); a target gone, merged or unsettled is not in it either."""
        store, target, expect = self.store, int(op["target"]), op["expect"]
        head = store._head_version(target)
        before = int(head["version_id"]) if head is not None else None
        now = state(store, target)
        seen = (int(expect["fact_id"]), int(expect["version_id"]), expect["fingerprint"], expect["status"])
        if seen != (target, now.get("version_id"), now.get("fingerprint"), now.get("status")):
            return target, before, "changed_since"
        return target, before, None

    def _expecting(self, op: dict, *, bring_back: bool = False, resume: bool = False):
        """The write through the store's own conditional transaction (`expecting`, joined to the operation's): its
        version check again, inside. A value the store refuses (a date in its future, a start or end against the
        neighbouring versions) raises ValueError out of apply, the operation rolled back with no receipt: the
        endpoint answers it `bad_request` (8.7: the request's codes write nothing)."""
        target = int(op["target"])
        return self.store.expecting({target: int(op["expect"]["version_id"])},
                                    bring_back=target if bring_back else None, resume=resume)

    def _change(self, op: dict) -> tuple:
        return self._rewrite(op, "change")

    def _correct(self, op: dict) -> tuple:
        return self._rewrite(op, "correct")

    def _resume(self, op: dict) -> tuple:
        return self._rewrite(op, "resume")

    def _rewrite(self, op: dict, how: str) -> tuple:
        """A new revision of the target through the store's own change_fact (with resume for an ended target) or
        correct_fact. Guards in the transaction, in the order of 8.3: expect, tombstone, a closed version of another
        fact (or a restore_of that is not a version of the target with this text), another current fact with this
        text, a merged copy's text, the screen. The same text with other metadata changes the target in place
        (update_fact: category, tags, keywords and names), as the source changed it."""
        store, rev = self.store, op["revision"]
        target, before, refused = self._expected(op)
        if refused:
            return refused, target, before
        content = rev["content"]
        fact = store._one("SELECT * FROM facts WHERE fact_id = ?", (target,))
        same_text = fact is not None and fact["content"] == content
        if not same_text:
            if store.forgotten_match(content) is not None:
                return "forgotten_here", target, before
            if _closed_elsewhere(store, content, target):
                return "past_version_here", target, before
            restore = op.get("restore_of")
            if restore is not None and store._one("SELECT 1 FROM fact_versions WHERE version_id = ? AND fact_id = ? "
                                                  "AND content = ?", (int(restore), target, content)) is None:
                return "past_version_here", target, before
            if store._one("SELECT 1 FROM facts WHERE content = ? AND fact_id != ?", (content, target)):
                return "exists", target, before
            if store._merged_head(content, target) is not None:
                return "merged_here", target, before
        if _screened(rev):
            return "screened", target, before
        tags = join_stored_tags(rev["tags"], list(rev["keywords"]))
        names = [e for e in rev["entities"] if isinstance(e, str)]
        source = {"via": "bridge", "platform": self.src_side, "session_id": op["op_id"], "origin": rev["origin"] or ""}
        with self._expecting(op, bring_back=how != "correct", resume=how == "resume"):
            if same_text:  # metadata changed in place at the source: here too, no new version (4.1)
                current = store._current_version(target)
                if how == "correct" and rev["valid_from"] is not None and rev["valid_from"] != current["valid_from"]:
                    store.correct_fact(target, None, valid_from=rev["valid_from"], tags=tags, entities=names,
                                       source=source)
                store.update_fact(target, tags=tags, category=rev["category"] or "general", entities=names,
                                  touch=False, source=source)
            elif how == "correct":
                store.correct_fact(target, content, valid_from=rev["valid_from"], entities=names, source=source,
                                   tags=tags)
                if (rev["category"] or "general") != store._one("SELECT category FROM facts WHERE fact_id = ?",
                                                                 (target,))["category"]:
                    store.update_fact(target, category=rev["category"] or "general", touch=False)
            else:
                store.change_fact(target, content, valid_from=rev["valid_from"], category=rev["category"] or "general",
                                  tags=tags, entities=names, source=source)
            if rev["status"] == "ended":  # changed and then ended at the source between two runs (8.8)
                self._end_now(target, rev["valid_to"], bool(rev["valid_to_exact"]))
        return {"change": "changed", "correct": "corrected", "resume": "resumed"}[how], target, before

    def _end_now(self, target: int, valid_to: str, exact: bool) -> None:
        """Close the target's current version as `ended` (end_fact's own step, which also takes an inexact end),
        inside the operation's transaction. ValueError for a date the store refuses: in its future, or no time held."""
        from .engine.history import parse_day

        store = self.store
        end = parse_day(valid_to, field="valid_to", today=store.today())
        fact = store._one("SELECT * FROM facts WHERE fact_id = ?", (target,))
        current = store._current_version(target)
        start = current["valid_from"]
        if start and (end < start or (end == start and exact)):  # as end_fact: it held for no time at all
            raise ValueError("valid_to is not after the fact's start")
        store._end(fact, current, end, exact)

    def _end(self, op: dict) -> tuple:
        """Close the target as `ended` with the source's end. A target already ended at `expect.version_id` is
        `already`, before `expect` (8.8): an end of an ended fact is a no-op."""
        store, target = self.store, int(op["target"])
        head = store._head_version(target)
        if head is not None and head["status"] == "ended" and int(head["version_id"]) == int(op["expect"]["version_id"]):
            return "already", target, int(head["version_id"])
        target, before, refused = self._expected(op)
        if refused:
            return refused, target, before
        with self._expecting(op):
            self._end_now(target, op["valid_to"], bool(op["valid_to_exact"]))
        return "ended", target, before

    def _revert(self, op: dict) -> tuple:
        """The target's own revert (revert_fact). The version it would make current — the ended head for an undone
        end, the one the current version replaced otherwise — must be `restore_of` (`changed_since`); the text it
        brings back was not forgotten here (`forgotten_here`), is no other current fact's (`exists`), and passes the
        screen with its tags and category (`screened`)."""
        from .engine.screen import _labels_problem
        from .tools import _PERSON, write_problem

        store = self.store
        target, before, refused = self._expected(op)
        if refused:
            return refused, target, before
        fact = store._one("SELECT * FROM facts WHERE fact_id = ?", (target,))
        head = store._head_version(target)
        if fact is None:  # undo an end: the ended head is current again
            back = head
        else:
            back = store._version(store._current_version(target)["supersedes"])
        if back is None or int(back["version_id"]) != int(op["restore_of"]):
            return "changed_since", target, before
        if fact is None or back["status"] != "ended":  # a text becomes current again (not: a resume undone)
            if store.forgotten_match(back["content"]) is not None:  # said again here as another fact, and forgotten
                return "forgotten_here", target, before
            if store._one("SELECT 1 FROM facts WHERE content = ? AND fact_id != ?", (back["content"], target)):
                return "exists", target, before
            if write_problem(back["content"], (back["src_origin"] or None) in _PERSON) or _labels_problem(
                    tags=back["tags"] or "", category=back["category"] or ""):
                return "screened", target, before
        with self._expecting(op, bring_back=True, resume=head is not None and head["status"] == "ended"):
            store.revert_fact(target, screen=lambda text, origin: write_problem(text, origin in _PERSON))
        return "reverted", target, before

    def _forget(self, op: dict) -> tuple:
        """The target's forget (forget_fact), checked in its transaction (12.2): gone already → `already`; the
        identity (a version the link agreed, with its digest in this store's key) → `not_same_fact`; a merged copy
        → `target_merged`; the facts merged into it now are not `expect_group` → `group_changed`. The target's current
        version and fingerprint are not checked: a forget wins over an edit (T-FGT-10). A keep takes its copies with
        it and lists them (`merged_copies`)."""
        store, target = self.store, int(op["target"])
        head = store._head_version(target)
        before = int(head["version_id"]) if head is not None else None
        known = head is not None or store._one("SELECT 1 FROM facts WHERE fact_id = ?", (target,)) is not None
        identity = op["identity"]
        if not known:  # gone: the same fact only when its tombstone holds the digest the link carried (8.8)
            gone = store._one("SELECT digests FROM forgotten WHERE fact_id = ?", (target,))
            held = json.loads(gone["digests"] or "[]") if gone is not None else []
            return ("already" if identity["digest"] in held else "not_same_fact"), target, before
        version = store._one("SELECT content FROM fact_versions WHERE version_id = ? AND fact_id = ?",
                             (int(identity["version_id"]), target))
        if version is None or not hmac.compare_digest(_digest(store, version["content"]), identity["digest"]):
            return "not_same_fact", target, before
        if store.merge_target(target) is not None or (head is not None and head["status"] == "merged"):
            return "target_merged", target, before
        if sorted(store._merge_group(target)) != sorted(int(i) for i in op["expect_group"]):
            return "group_changed", target, before
        done = store.forget_fact(target)
        return "forgotten", target, before, {"merged_copies": list(done.get("merged_copies", []))}

    # -- promote (13): three requests, each to the store it writes -----------------------------------------------

    def _promote_add(self, op: dict) -> tuple:
        """Step 1, in the main store: exactly as `add` (its guards: exists, forgotten_here, past_version_here,
        merged_here, screened)."""
        return self._add(op)

    def _moved_approved(self, target: int, fingerprint: str) -> bool:
        return bool(_table_ready(self.store, "bridge_approvals") and self.store._one(
            "SELECT 1 FROM bridge_approvals WHERE pair = ? AND fact_id = ? AND fingerprint = ? AND decision = 'move'",
            (self.pair, target, fingerprint)))

    def _promote_bind(self, op: dict) -> tuple:
        """Step 2, in the inbox: the inbox copy is still the revision shown (`expect`, else changed_since) and the
        owner's `move` approval of it stands (else not_approved). Nothing written but the receipt, whose `peer` is
        the main copy's address."""
        target, before, refused = self._expected(op)
        if refused:
            return refused, target, before
        if not self._moved_approved(target, op["expect"]["fingerprint"]):
            return "not_approved", target, before
        return "bound", target, before, {"_peer": op["main"]}

    def _promote_clear(self, op: dict) -> tuple:
        """Step 3, in the inbox: its own step 2 must be there (`bind_op`, bound, for this target; else not_approved);
        an inbox copy the owner forgot meanwhile (a tombstone, and no `moved` receipt) is user_forgotten — that
        forget is the owner's and goes on to the other copies; a copy not in `expect` is changed_since. Then the
        inbox copy is forgotten in this very transaction and the receipt flagged `moved`: only a transaction that
        itself deletes the still-existing copy of the expected revision sets it (T-PRM-02). A clear after another
        clear already moved the copy is `already`, without the flag."""
        store, target = self.store, int(op["target"])
        bind = self.receipt(op["bind_op"])
        if bind is None or bind["kind"] != "promote_bind" or bind["result"] != "bound" or \
                bind["target_fact_id"] != target or bind["pair"] != self.pair:
            head = store._head_version(target)
            return "not_approved", target, int(head["version_id"]) if head is not None else None
        head = store._head_version(target)
        before = int(head["version_id"]) if head is not None else None
        if head is None and store._one("SELECT 1 FROM forgotten WHERE fact_id = ?", (target,)):
            moved = store._one("SELECT 1 FROM bridge_receipts WHERE dst_base = ? AND target_fact_id = ? AND kind = "
                               "'promote_clear' AND instr(',' || flags || ',', ',moved,') > 0", (self.dst_base, target))
            return ("already" if moved else "user_forgotten"), target, before
        target, before, refused = self._expected(op)
        if refused:
            return refused, target, before
        done = store.forget_fact(target)
        return MOVED, target, before, {"_moved": True, "merged_copies": list(done.get("merged_copies", []))}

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
