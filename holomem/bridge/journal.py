"""The orchestrator's journal of one pair (docs/bridge.md 9.1, 9.2): `~/.holographic/bridge/<pair>/journal.db`.

SQLite, readable by the user only where the OS allows it, and never any fact text: the pair (name, generation, the pair
key — the only secret —, directions, frozen flag and reason), its stores (path, side, role, endpoint, bound `base_id`,
last epoch, last confirmed `op_id`), the intents of every run (`planned` → `sent` → `confirmed` / `refused`, or `void`
when a lookup found that a `sent` one never reached its store), the links with their agreed state, the forgets whose
file rewrite is still pending, and the questions for the owner (kinds, addresses, codes).

The journal stays in SQLite's rollback-journal mode (not WAL), so a read-only open (`mode=ro`, `--dry-run`, `status`)
leaves the file and its folder byte for byte as they were (T-DRY-01).
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS pair (
    name          TEXT PRIMARY KEY,
    generation    INTEGER NOT NULL,
    pair_key      TEXT NOT NULL,              -- 32 random bytes as hex: the only secret
    directions    TEXT NOT NULL,              -- JSON ["hermes->holomem", ...]
    frozen        INTEGER NOT NULL DEFAULT 0,
    frozen_reason TEXT,                       -- a code of 8.7
    frozen_store  TEXT,                       -- the label of the store that froze it
    created_at    TEXT NOT NULL,
    move_after_days INTEGER                   -- 5, 13: days before an inbox fact's move question; null: the default
)""",
    """CREATE TABLE IF NOT EXISTS stores (
    label    TEXT PRIMARY KEY,
    side     TEXT NOT NULL,                   -- holomem / hermes
    role     TEXT NOT NULL,                   -- source / receiver / main
    path     TEXT NOT NULL,
    endpoint TEXT,                            -- JSON {"local": [argv]} / {"ssh": {...}}; null: holomem's own launcher
    base_id  TEXT,                            -- bound at the first identify
    epoch    INTEGER NOT NULL DEFAULT 0,      -- the epoch this journal last saw begin_run set there
    last_op  TEXT                             -- the newest op_id confirmed in this store
)""",
    """CREATE TABLE IF NOT EXISTS runs (
    run         INTEGER PRIMARY KEY AUTOINCREMENT,
    generation  INTEGER NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    outcome     TEXT,
    counts      TEXT
)""",
    """CREATE TABLE IF NOT EXISTS intents (
    op_id   TEXT PRIMARY KEY,
    run     INTEGER NOT NULL,
    kind    TEXT NOT NULL,
    store   TEXT NOT NULL,                    -- the label of the store written
    src     TEXT,                             -- base_id:fact_id@version_id
    dst     TEXT,                             -- base_id:fact_id of the target, or base_id for an add
    link_id INTEGER,
    expect  TEXT,                             -- JSON: expected state / identity (ids, versions, hashes)
    detail  TEXT,                             -- JSON: what the answer is settled with (ids, versions, hashes)
    state   TEXT NOT NULL,                    -- planned / sent / confirmed / refused / void
    result  TEXT,
    at      TEXT NOT NULL
)""",
    "CREATE INDEX IF NOT EXISTS idx_intents_state ON intents(state)",
    """CREATE TABLE IF NOT EXISTS links (
    link_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    a                TEXT NOT NULL,           -- base_id:fact_id where the text came from
    b                TEXT NOT NULL,
    a_store          TEXT NOT NULL,
    b_store          TEXT NOT NULL,
    a_fact           INTEGER NOT NULL,
    b_fact           INTEGER NOT NULL,
    origin_a         TEXT NOT NULL,
    origin_b         TEXT NOT NULL,
    kind             TEXT NOT NULL,           -- own / foreign
    agreed_a_version INTEGER,
    agreed_a_fp      TEXT,
    agreed_a_core    TEXT,
    agreed_a_status  TEXT,
    agreed_a_digest  TEXT,
    agreed_a_group   TEXT,
    agreed_b_version INTEGER,
    agreed_b_fp      TEXT,
    agreed_b_status  TEXT,
    agreed_b_digest  TEXT,
    agreed_b_group   TEXT,
    a_digests        TEXT NOT NULL DEFAULT '[]',
    b_digests        TEXT NOT NULL DEFAULT '[]',
    history          TEXT NOT NULL DEFAULT '[]',  -- JSON [[a_version, a_fp, b_version, b_fp], ...]: agreed pairs
    last_op_a        TEXT,
    last_op_b        TEXT,
    peer             TEXT,                    -- promote (13): the main copy's address while it is moved on
    peer_store       TEXT,
    peer_fact        INTEGER,
    peer_state       TEXT,                    -- JSON: the main copy as promote_add's receipt left it
    promote          TEXT,                    -- null / added / bound: the step of 13 last confirmed
    promote_expect   TEXT,                    -- JSON: the inbox revision step 0 emitted (expect of steps 2, 3)
    promote_ops      TEXT,                    -- JSON {"add": op_id, "bind": op_id}
    state            TEXT NOT NULL,           -- active / frozen / diverged / forget_pending / merge_question /
                                              -- unlinked / forgotten
    reason           TEXT,
    updated_run      INTEGER
)""",
    """CREATE TABLE IF NOT EXISTS pending_cleanup (
    cleanup_id INTEGER PRIMARY KEY AUTOINCREMENT,
    store      TEXT NOT NULL,
    address    TEXT NOT NULL,                 -- base_id:fact_id forgotten there
    detail     TEXT NOT NULL,                 -- JSON: the forget's src, src_fingerprint, src_side, identity, group
    file       TEXT NOT NULL,                 -- pending / done
    run        INTEGER NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS questions (
    question_id INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT NOT NULL UNIQUE,
    kind        TEXT NOT NULL,
    link_id     INTEGER,
    a           TEXT,
    b           TEXT,
    code        TEXT,
    run         INTEGER,
    state       TEXT NOT NULL DEFAULT 'open', -- open / answered / done / dropped / closed
    answer      TEXT                          -- the owner's choice (`holomem bridge answer`)
)""",
)
_JSON = {"directions", "endpoint", "expect", "detail", "agreed_a_group", "agreed_b_group", "a_digests", "b_digests",
         "history", "counts", "peer_state", "promote_expect", "promote_ops"}
# columns a later phase added to `links`: a journal made before gets them on its next open (additive)
_LINK_COLUMNS = {"peer_store": "TEXT", "peer_fact": "INTEGER", "peer_state": "TEXT", "promote": "TEXT",
                 "promote_expect": "TEXT", "promote_ops": "TEXT"}
_PAIR_COLUMNS = {"move_after_days": "INTEGER"}  # phase F5
_QUESTION_COLUMNS = {"answer": "TEXT"}
# The owner's choices per kind of question (docs/bridge.md 11-13), and what `rebind` alone answers.
CHOICES = {
    "two_edits": ("keep-mine", "take-source"),          # row 9: both sides edited
    "foreign_change": ("send", "keep"),                 # row 13: a foreign link's source changed
    "forget_foreign": ("forget-there", "unlink"),       # 12.3
    "forget_unconfirmed": ("forget-there", "unlink"),   # 12.1: the tombstone does not name the linked text
    "forget_merged": ("forget-there", "unlink"),        # 12.3
    "source_merged": ("forget-copy", "unlink"),         # row 14
    "receiver_merged": ("forget-copy", "unlink"),       # row 15
    "moved_unknown": ("unlink",),                       # 13: moved on, the journal lacks the main copy
    "add_refused": ("retry", "drop"),                   # row 2
    "refused": ("retry", "drop"),
    "forget_refused": ("retry", "unlink"),
    "promote_refused": ("retry", "drop"),               # 13
}


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _restrict(path: Path) -> None:
    """Owner-only, where the OS has such modes (the pair key is in this file)."""
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)


def _row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    found = dict(row)
    for key in _JSON & set(found):
        if found[key] is not None:
            found[key] = json.loads(found[key])
    return found


def _value(key: str, value):
    return json.dumps(value) if key in _JSON and value is not None else value


class Journal:
    """One pair's journal. *readonly*: opened `mode=ro` (no DDL, no write: --dry-run and status)."""

    def __init__(self, path: Path, *, readonly: bool = False, create: bool = False):
        self.path = Path(path)
        if readonly:
            self._con = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None)
        else:
            if not create and not self.path.is_file():
                raise FileNotFoundError(self.path)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._con = sqlite3.connect(self.path, isolation_level=None, timeout=10.0)
            self._con.execute("PRAGMA journal_mode = DELETE")
            for statement in _SCHEMA:
                self._con.execute(statement)
            have = {row[1] for row in self._con.execute("PRAGMA table_info(links)")}
            for column, kind in _LINK_COLUMNS.items():
                if column not in have:
                    self._con.execute(f"ALTER TABLE links ADD COLUMN {column} {kind}")
            for table, columns in (("pair", _PAIR_COLUMNS), ("questions", _QUESTION_COLUMNS)):
                have = {row[1] for row in self._con.execute(f"PRAGMA table_info({table})")}
                for column, kind in columns.items():
                    if column not in have:
                        self._con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
            _restrict(self.path)
        self._con.row_factory = sqlite3.Row
        self.readonly = readonly
        self._depth = 0

    @contextlib.contextmanager
    def tx(self):
        """One write transaction of the journal (nested calls join it): every write of a step — an intent settled
        with its link, agreed state and the store's last operation; a re-bind — lands whole or not at all, so a run
        killed in between leaves the journal as before the step and the next run recovers by lookup (9.5)."""
        if self._depth:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        self._con.execute("BEGIN IMMEDIATE")
        self._depth = 1
        try:
            yield
            self._con.execute("COMMIT")
        except BaseException:
            self._con.execute("ROLLBACK")
            raise
        finally:
            self._depth = 0

    def close(self) -> None:
        self._con.close()

    def __enter__(self) -> "Journal":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _all(self, sql: str, params=()) -> list[dict]:
        return [_row(r) for r in self._con.execute(sql, params).fetchall()]

    def _one(self, sql: str, params=()) -> dict | None:
        return _row(self._con.execute(sql, params).fetchone())

    def _set(self, table: str, where: str, key, fields: dict) -> None:
        if not fields:
            return
        names = ", ".join(f"{name} = ?" for name in fields)
        self._con.execute(f"UPDATE {table} SET {names} WHERE {where} = ?",
                          [_value(name, value) for name, value in fields.items()] + [key])

    # -- the pair and its stores -------------------------------------------------------------------------------------

    def create(self, name: str, generation: int, pair_key: str, directions: list[str], stores: list[dict], *,
               move_after_days: int | None = None) -> None:
        with self._con:
            self._con.execute("BEGIN")
            self._con.execute("INSERT INTO pair (name, generation, pair_key, directions, created_at, move_after_days) "
                              "VALUES (?, ?, ?, ?, ?, ?)",
                              (name, generation, pair_key, json.dumps(directions), now(), move_after_days))
            for store in stores:
                self._con.execute("INSERT INTO stores (label, side, role, path, endpoint) VALUES (?, ?, ?, ?, ?)",
                                  (store["label"], store["side"], store["role"], store["path"],
                                   _value("endpoint", store.get("endpoint"))))

    def pair(self) -> dict:
        return self._one("SELECT * FROM pair")

    def set_pair(self, **fields) -> None:
        names = ", ".join(f"{name} = ?" for name in fields)
        self._con.execute(f"UPDATE pair SET {names}", [_value(n, v) for n, v in fields.items()])

    def stores(self) -> list[dict]:
        return self._all("SELECT * FROM stores ORDER BY rowid")

    def set_store(self, label: str, **fields) -> None:
        self._set("stores", "label", label, fields)

    def freeze(self, reason: str, store: str | None) -> None:
        self.set_pair(frozen=1, frozen_reason=reason, frozen_store=store)

    # -- runs and intents ----------------------------------------------------------------------------------------------

    def start_run(self, generation: int) -> int:
        return self._con.execute("INSERT INTO runs (generation, started_at) VALUES (?, ?)",
                                 (generation, now())).lastrowid

    def finish_run(self, run: int, outcome: str, counts: dict) -> None:
        self._set("runs", "run", run, {"finished_at": now(), "outcome": outcome, "counts": counts})

    def put_intent(self, op_id: str, *, run: int, kind: str, store: str, src: str | None, dst: str | None,
                   link_id: int | None, expect, detail: dict, state: str) -> None:
        """Recorded before the request leaves (9.3 step 7). A retry of the same op_id (a begin_run whose answer was
        lost) keeps its row and is sent again."""
        self._con.execute(
            "INSERT INTO intents (op_id, run, kind, store, src, dst, link_id, expect, detail, state, at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(op_id) DO UPDATE SET state = excluded.state, "
            "run = excluded.run, at = excluded.at",
            (op_id, run, kind, store, src, dst, link_id, _value("expect", expect), _value("detail", detail), state,
             now()))

    def set_intent(self, op_id: str, state: str, result: str | None = None) -> None:
        self._set("intents", "op_id", op_id, {"state": state, "result": result, "at": now()})

    def intents(self, state: str | None = None) -> list[dict]:
        if state is None:
            return self._all("SELECT * FROM intents ORDER BY rowid")
        return self._all("SELECT * FROM intents WHERE state = ? ORDER BY rowid", (state,))

    # -- links ---------------------------------------------------------------------------------------------------------

    def add_link(self, **fields) -> int:
        names = ", ".join(fields)
        return self._con.execute(f"INSERT INTO links ({names}) VALUES ({', '.join('?' * len(fields))})",
                                 [_value(n, v) for n, v in fields.items()]).lastrowid

    def link(self, link_id: int) -> dict | None:
        return self._one("SELECT * FROM links WHERE link_id = ?", (link_id,))

    def links(self) -> list[dict]:
        return self._all("SELECT * FROM links ORDER BY link_id")

    def set_link(self, link_id: int, **fields) -> None:
        self._set("links", "link_id", link_id, fields)

    # -- questions and cleanup -----------------------------------------------------------------------------------------

    def ask(self, key: str, kind: str, *, link_id: int | None = None, a: str | None = None, b: str | None = None,
            code: str | None = None, run: int | None = None) -> bool:
        """A question for the owner, once per key; True when it is new, or asked again after an answer was acted on
        and the same situation came back."""
        cur = self._con.execute(
            "INSERT INTO questions (key, kind, link_id, a, b, code, run) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET state = 'open', answer = NULL, code = excluded.code, run = excluded.run "
            "WHERE questions.state = 'done'", (key, kind, link_id, a, b, code, run))
        return cur.rowcount > 0

    def asked(self, key: str) -> bool:
        """Waiting for the owner, answered and not acted on yet, or dropped by the owner for good."""
        return self._one("SELECT 1 AS x FROM questions WHERE key = ? AND state IN ('open', 'answered', 'dropped')",
                         (key,)) is not None

    def answered(self, key: str) -> str | None:
        """The owner's choice for the question *key*, while it waits to be acted on."""
        found = self._one("SELECT answer FROM questions WHERE key = ? AND state = 'answered'", (key,))
        return found["answer"] if found else None

    def answer(self, question_id: int, choice: str) -> dict:
        """Record the owner's *choice* for an open question (KeyError: no such open question; ValueError: not one
        of its choices). The next run acts on it: `drop` then closes it for good."""
        found = self._one("SELECT * FROM questions WHERE question_id = ? AND state IN ('open', 'answered')",
                          (question_id,))
        if found is None:
            raise KeyError(question_id)
        if choice not in CHOICES.get(found["kind"], ()):
            raise ValueError(choice)
        self._con.execute("UPDATE questions SET state = 'answered', answer = ? WHERE question_id = ?",
                          (choice, question_id))
        return {**found, "answer": choice}

    def acted(self, key: str, *, dropped: bool = False) -> None:
        """An answered question acted on: done (asked again if the same situation comes back), or dropped (never
        asked again, and what it held back stays held back)."""
        self._con.execute("UPDATE questions SET state = ? WHERE key = ? AND state = 'answered'",
                          ("dropped" if dropped else "done", key))

    def answers(self) -> list[dict]:
        return self._all("SELECT * FROM questions WHERE state = 'answered' ORDER BY question_id")

    def questions(self) -> list[dict]:
        return self._all("SELECT * FROM questions WHERE state IN ('open', 'answered') ORDER BY question_id")

    def close_questions(self, kind: str) -> None:
        self._con.execute("UPDATE questions SET state = 'closed' WHERE kind = ? AND state = 'open'", (kind,))

    def add_cleanup(self, store: str, address: str, detail: dict, file: str, run: int) -> None:
        if self._one("SELECT 1 AS x FROM pending_cleanup WHERE store = ? AND address = ? AND file = 'pending'",
                     (store, address)) is None:
            self._con.execute("INSERT INTO pending_cleanup (store, address, detail, file, run) VALUES (?, ?, ?, ?, ?)",
                              (store, address, json.dumps(detail), file, run))

    def cleanups(self) -> list[dict]:
        return self._all("SELECT * FROM pending_cleanup WHERE file = 'pending' ORDER BY cleanup_id")

    def set_cleanup(self, cleanup_id: int, file: str) -> None:
        self._set("pending_cleanup", "cleanup_id", cleanup_id, {"file": file})
