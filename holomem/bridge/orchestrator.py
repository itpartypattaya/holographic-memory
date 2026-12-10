"""The orchestrator of the fact bridge `bridge/1` (docs/bridge.md 9-12): `holomem bridge sync|status|rebind <pair>`.

A run (9.3): the lock file beside the journal (`busy`), the stores checked against their bound identity (`wrong_store`,
`same_store`), `begin_run` in every store (10.2: `rolled_back`, `epoch_mismatch`, `wrong_generation` freeze the pair),
the intents a lost answer left `sent` looked up by their own `op_id` (9.5), `export` of the sources and `lookup` of the
linked facts, the plan by the comparison rules of section 11 — forgets in both directions first, then ends and other
changes, then new facts —, each operation recorded `planned` → `sent` before it leaves and settled from its answer,
the agreed state of a link always taken from the receipt (9.4), the pending file rewrites of forgets retried (12.4),
and a report of kinds, addresses and codes.

Fact text is only in this process's memory while a run lasts: an exported revision goes into the request that writes
it, or into a `compare` lookup, and nowhere else — not the journal, not the report, not an exception (14).

`--dry-run` is its own read-only path: no lock file, no `identify`, no `begin_run`, the journal opened `mode=ro`; it
reads the stores through `export` and `lookup` only and prints the plan (T-DRY-01, T-PRIV-03).

The inbox's recall rules (F4), the owner's answers (F5, `approvals`) and `setup` / `check` (F7) are not here; links
keep `origin_a`, `origin_b` and `peer` for them.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .. import bridge_store as bs
from ..engine.home import home
from . import transport
from .journal import Journal

PROTOCOL = "bridge/1"
PAIR_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SIDES = ("holomem", "hermes")
ROLES = ("source", "receiver", "main")
DONE = {"added", "linked", "changed", "corrected", "ended", "resumed", "reverted", "forgotten", "already", "bound", "moved"}
FREEZES = {"wrong_generation", "epoch_mismatch", "rolled_back", "wrong_store"}
UNUSABLE = {"no_store", "store_too_new", "internal_error"}
LIVE = ("active", "diverged", "frozen", "forget_pending", "merge_question")  # links still watched

Caller = Callable[[dict, dict], "transport.Answer | transport.TransportFailed"]


class PairError(Exception):
    """A pair that cannot be made or run: *code* (no fact text)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# -- the pair: where it lives, how it is made, how its endpoints are reached --------------------------------------

def pair_dir(name: str) -> Path:
    if not PAIR_NAME.fullmatch(name or ""):
        raise PairError("bad_pair_name")
    return home() / "bridge" / name


def journal_path(name: str) -> Path:
    return pair_dir(name) / "journal.db"


def inbox_path(name: str) -> Path:
    """holomem's receiving store of a pair (3.3): beside the journal, never where holomem's recall opens a store
    (`memory_store.db`, `projects/<key>.db`) nor where a dream lists stores (`projects/*.db`)."""
    return pair_dir(name) / "inbox.db"


def create_pair(name: str, stores: list[dict], directions: list[str], *, move_after_days: int | None = None) -> Path:
    """A pair's journal with its configuration (9.1): *stores* `{"label", "side", "role", "path", "endpoint"}` —
    role `source`, `receiver` or `main` (holomem's main store, where the inbox's facts are moved on, 13); a holomem
    receiver is the pair's inbox, `inbox_path(name)`, and a path given for it must be that one; the main store's
    path defaults to holomem's configured store; endpoint None (holomem's own launcher with this interpreter, 6.2),
    `{"local": [argv...]}` or `{"ssh": {"host": ..., "command": [...], "client": [...]}}` —, *directions*
    `"<side>-><side>"`: per direction at least one source of the first side and exactly one receiver of the other.
    *move_after_days*: how many days after an inbox fact arrived the owner is asked to move it on (phase F5; None:
    the default, 7). A new pair key, generation 1. PairError when the configuration does not hold together or the pair exists."""
    from .. import config

    path = journal_path(name)
    inbox = inbox_path(name).expanduser().resolve()
    stores = [dict(s) for s in stores]
    for store in stores:
        if store.get("side") == "holomem" and store.get("role") == "receiver":
            if store.get("path") and Path(store["path"]).expanduser().resolve() != inbox:
                raise PairError("inbox_path")  # quarantine: anywhere else recall or a dream could read it
            store["path"] = str(inbox)
        if store.get("role") == "main" and not store.get("path"):
            store["path"] = str(config.load().db_path)
    if inbox == config.load().db_path.expanduser().resolve():
        raise PairError("inbox_path")
    labels = [s.get("label") for s in stores]
    if len(set(labels)) != len(labels) or not all(isinstance(x, str) and x for x in labels):
        raise PairError("bad_store_labels")
    for store in stores:
        if store.get("side") not in SIDES or store.get("role") not in ROLES or not store.get("path"):
            raise PairError("bad_store")
        if store["side"] != "holomem" and not store.get("endpoint"):
            raise PairError("endpoint_required")  # only holomem's own launcher is known here (6.2)
        _endpoint(store)  # its shape
    if not directions or len(set(directions)) != len(directions):
        raise PairError("bad_directions")
    for direction in directions:
        src, _, dst = direction.partition("->")
        if src not in SIDES or dst not in SIDES or src == dst:
            raise PairError("bad_directions")
        if not any(s["side"] == src and s["role"] == "source" for s in stores) or \
                sum(s["side"] == dst and s["role"] == "receiver" for s in stores) != 1:
            raise PairError("bad_directions")
    mains = [s for s in stores if s["role"] == "main"]
    if len(mains) > 1 or any(s["side"] != "holomem" or not any(
            r["side"] == "holomem" and r["role"] == "receiver" for r in stores) for s in mains):
        raise PairError("bad_main")  # one main store, on the PC, beside the inbox (13)
    if move_after_days is not None and (type(move_after_days) is not int or not 0 <= move_after_days <= 3650):
        raise PairError("bad_move_after_days")
    if path.exists():
        raise PairError("pair_exists")
    rows = [{**s, "path": str(Path(s["path"]).expanduser().resolve())} for s in stores]
    with Journal(path, create=True) as journal:
        journal.create(name, 1, secrets.token_hex(32), list(directions), rows, move_after_days=move_after_days)
    return path


def _endpoint(store: dict) -> transport.Local | transport.Ssh:
    """The endpoint of a store: configured, or holomem's own endpoint through the interpreter running this
    orchestrator — `holomem` need not be on PATH (6.2)."""
    found = store.get("endpoint")
    if isinstance(found, str):
        found = json.loads(found)
    if not found:
        return transport.Local((sys.executable, "-m", "holomem", "bridge", "endpoint", "--db", store["path"]))
    if set(found) == {"local"} and isinstance(found["local"], list) and found["local"]:
        return transport.Local(tuple(str(x) for x in found["local"]))
    if set(found) == {"ssh"} and isinstance(found["ssh"], dict) and found["ssh"].get("host"):
        ssh = found["ssh"]
        return transport.Ssh(ssh["host"], tuple(ssh.get("command") or ()), tuple(ssh.get("client") or ("ssh",)))
    raise PairError("bad_endpoint")


def default_call(store: dict, request: dict):
    return transport.call(_endpoint(store), request)


# -- run lock (9.3 step 1) --------------------------------------------------------------------------------------------

class Busy(Exception):
    pass


@contextlib.contextmanager
def run_lock(journal: Path):
    """An exclusive OS lock on `journal.db.lock` beside the journal: held while the run lasts and released by the OS
    if the process dies, so a crash never leaves the pair `busy`. The file itself stays."""
    path = journal.with_name(journal.name + ".lock")
    handle = open(path, "a+b")
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise Busy() from None
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        handle.close()


# -- the report ---------------------------------------------------------------------------------------------------

@dataclass
class Report:
    """What a run did, as kinds, addresses and codes (14): `lines` are printed; `code` is the run's outcome."""

    pair: str
    code: str = "ok"
    lines: list[str] = field(default_factory=list)
    kinds: Counter = field(default_factory=Counter)
    results: Counter = field(default_factory=Counter)
    questions: list[str] = field(default_factory=list)
    cleanup: list[str] = field(default_factory=list)
    plan: list[str] = field(default_factory=list)

    @property
    def operations(self) -> int:
        return sum(self.kinds.values())

    @property
    def exit_code(self) -> int:
        return {"ok": 0, "dry_run": 0, "transport_failed": 3, "no_store": 3, "store_too_new": 3,
                "internal_error": 3}.get(self.code, 2)

    def text(self) -> str:
        out = [f"pair {self.pair}: {self.code}", *self.lines]
        if self.plan:
            out += ["plan:", *(f"  {line}" for line in self.plan)]
        kinds = ", ".join(f"{k} {n}" for k, n in sorted(self.kinds.items()))
        out.append(f"{self.operations} operations" + (f" ({kinds})" if kinds else ""))
        if self.results:
            out.append("results: " + ", ".join(f"{k} {n}" for k, n in sorted(self.results.items())))
        if self.questions:
            out += ["new questions:", *(f"  {q}" for q in self.questions)]
        out += self.cleanup
        return "\n".join(out) + "\n"


# -- what the stores say (9.3 step 5) ---------------------------------------------------------------------------------

@dataclass
class Seen:
    """One run's view of the stores: per source its export entries and lookup states, per receiver its lookup
    states and compare codes. In memory only: export entries hold revisions (text)."""

    exports: dict = field(default_factory=dict)      # label -> {fact_id: entry}
    states: dict = field(default_factory=dict)       # label -> {fact_id: state}
    compares: dict = field(default_factory=dict)     # label -> {fact_id: same / same_core / different}
    unreadable: dict = field(default_factory=dict)   # label -> code
    promote: dict = field(default_factory=dict)      # inbox label -> {fact_id: entry of export purpose promote}


@dataclass
class Op:
    """A write planned by the rules of 11. *revision* holds text: memory only, never journaled."""

    phase: int                   # 0 forget, 1 end and other changes, 2 new facts (9.3 step 6), 3 promote (13)
    kind: str
    dst: str                     # label of the store written
    src_side: str
    src: str                     # base_id:fact_id@version_id the operation comes from
    src_fp: str
    target: int | None = None
    expect: dict | None = None
    revision: dict | None = field(default=None, repr=False)
    fields: dict = field(default_factory=dict)
    link: int | None = None
    detail: dict = field(default_factory=dict)   # text-free: what its answer is settled with

    def line(self, bases: dict) -> str:
        where = f"{bases.get(self.dst) or self.dst}:{self.target}" if self.target is not None else (
            f"{self.dst}")
        return f"{self.kind} {self.src} -> {where}"


@dataclass
class Plan:
    ops: list[Op] = field(default_factory=list)
    questions: list[tuple] = field(default_factory=list)   # (key, kind, link_id, a, b, code)
    links: list[tuple] = field(default_factory=list)       # (link_id, fields)
    waiting: Counter = field(default_factory=Counter)      # facts held back, by status


class Orchestrator:
    """One pair. *call(store_row, request) -> Answer | TransportFailed*: how a request reaches a store's endpoint
    (default: the transport to its configured endpoint)."""

    def __init__(self, name: str, *, call: Caller | None = None):
        self.name = name
        self.path = journal_path(name)
        if not self.path.is_file():
            raise PairError("no_pair")
        self.caller = call or default_call

    # -- requests ------------------------------------------------------------------------------------------------

    def _ask(self, store: dict, request: dict):
        return self.caller(store, {"protocol": PROTOCOL, "pair": self.name, **request})

    def _read(self, store: dict, base: str | None, op: str, **fields) -> dict | str:
        """A read path (export / lookup) naming the store's identity: the document, or a code."""
        got = self._ask(store, {"op": op, "store": base, **fields})
        if isinstance(got, transport.TransportFailed):
            return got.code
        return got.error or got.document

    # -- observation (5) and planning (6): shared by sync, --dry-run and a frozen pair --------------------------

    def _observe(self, journal: Journal, stores: dict, bases: dict, generation: int) -> Seen:
        seen = Seen()
        links = [ln for ln in journal.links() if ln["state"] in LIVE]
        for label, store in stores.items():
            if store["role"] != "source":
                continue
            linked = [{"fact_id": ln["a_fact"], "agreed_version": ln["agreed_a_version"],
                       "agreed_fingerprint": ln["agreed_a_fp"], "agreed_core_fingerprint": ln["agreed_a_core"]}
                      for ln in links if ln["a_store"] == label]
            got = self._read(store, bases.get(label), "export", generation=generation, linked=linked,
                             candidates=True)
            if isinstance(got, str):
                seen.unreadable[label] = got
                continue
            seen.exports[label] = {e["fact_id"]: e for e in got["facts"]}
            targets = sorted(seen.exports[label])
            if targets:
                got = self._read(store, bases.get(label), "lookup", generation=generation,
                                 items=[{"target": t} for t in targets])
                if isinstance(got, str):
                    seen.unreadable[label] = got
                    continue
                seen.states[label] = {i["target"]: i["state"] for i in got["items"]}
        has_main = any(s["role"] == "main" for s in stores.values())
        for label, store in stores.items():
            if store["role"] not in ("receiver", "main"):
                continue
            if has_main and store["role"] == "receiver" and store["side"] == "holomem" and bases.get(label):
                got = self._read(store, bases[label], "export", generation=generation, linked=[], candidates=True,
                                 purpose="promote")  # step 0 of 13: what the owner allowed to move on
                if isinstance(got, str):
                    seen.unreadable[label] = got
                    continue
                seen.promote[label] = {e["fact_id"]: e for e in got["facts"]}
            items = []
            for ln in links:
                if ln["b_store"] == label:
                    item = {"target": ln["b_fact"]}
                    entry = seen.exports.get(ln["a_store"], {}).get(ln["a_fact"])
                    if entry and "revision" in entry and entry.get("fingerprint") != ln["agreed_a_fp"]:
                        item["compare"] = entry["revision"]  # the source's new revision: compared there, code back
                    items.append(item)
                if ln["peer_store"] == label and ln["promote"]:  # the main copy of a promote under way
                    items.append({"target": ln["peer_fact"]})
            if not items:
                continue
            got = self._read(store, bases.get(label), "lookup", generation=generation, items=items)
            if isinstance(got, str):
                seen.unreadable[label] = got
                continue
            seen.states[label] = {i["target"]: i["state"] for i in got["items"]}
            seen.compares[label] = {i["target"]: i["compare"] for i in got["items"] if "compare" in i}
        return seen

    def _plan(self, journal: Journal, stores: dict, bases: dict, seen: Seen, directions: list[str]) -> Plan:
        plan = Plan()
        linked = set()
        for ln in journal.links():
            if ln["state"] not in LIVE:
                continue
            linked.add((ln["a_store"], ln["a_fact"]))
            if ln["a_store"] in seen.unreadable or ln["b_store"] in seen.unreadable:
                continue
            self._plan_link(journal, ln, seen, stores, bases, plan)
        for direction in directions:
            src_side, _, dst_side = direction.partition("->")
            receiver = next(label for label, s in stores.items() if s["side"] == dst_side and s["role"] == "receiver")
            for label, store in stores.items():
                if store["role"] != "source" or store["side"] != src_side or label not in seen.exports:
                    continue
                for fact_id, entry in seen.exports[label].items():
                    if (label, fact_id) in linked:
                        continue
                    if "revision" not in entry or entry["status"] not in ("current", "ended"):
                        plan.waiting[entry["status"]] += 1
                        continue
                    address = f"{bases[label]}:{fact_id}"
                    if journal.asked(f"add|{address}|{entry['fingerprint']}"):
                        continue  # refused before, waiting for the owner
                    group = seen.states.get(label, {}).get(fact_id, {}).get("group", [])
                    plan.ops.append(Op(2, "add", receiver, src_side, f"{address}@{entry['version_id']}",
                                       entry["fingerprint"], revision=entry["revision"],
                                       detail={"a_store": label, "a_fact": fact_id, "a": _a_state(entry, group)}))
        busy = {op.link for op in plan.ops} | {q[2] for q in plan.questions}
        for ln in journal.links():
            if ln["state"] == "active" and ln["link_id"] not in busy and ln["b_store"] not in seen.unreadable:
                self._plan_promote(journal, ln, seen, stores, bases, plan)
        plan.ops.sort(key=lambda op: op.phase)
        return plan

    def _plan_promote(self, journal: Journal, ln: dict, seen: Seen, stores: dict, bases: dict, plan: Plan) -> None:
        """13: the next step of moving the link's inbox copy on into the main store — step 1 for a copy whose
        revision the owner allowed to move on (step 0's export), else the step after the last one confirmed."""
        main = next((label for label, s in stores.items() if s["role"] == "main"), None)
        if main is None or ln["b_store"] not in seen.promote:
            return
        if ln["promote"]:
            op = promote_step(ln, bases)
            if op is not None and not journal.asked(f"promote|{ln['link_id']}|{ln['promote_expect']['fingerprint']}"):
                plan.ops.append(op)
            return
        entry = seen.promote[ln["b_store"]].get(ln["b_fact"])
        if not entry or "revision" not in entry or entry["status"] not in ("current", "ended"):
            return
        if journal.asked(f"promote|{ln['link_id']}|{entry['fingerprint']}"):
            return
        expect = {"fact_id": ln["b_fact"], "version_id": entry["version_id"], "fingerprint": entry["fingerprint"],
                  "status": entry["status"]}
        plan.ops.append(Op(3, "promote_add", main, "holomem", f"{ln['b']}@{entry['version_id']}", entry["fingerprint"],
                           revision=entry["revision"], link=ln["link_id"], detail={"expect": expect}))

    def _plan_link(self, journal: Journal, ln: dict, seen: Seen, stores: dict, bases: dict, plan: Plan) -> None:
        """The rules of 11 for one link, against the agreed state (never version_id alone)."""
        lid, a_label, b_label = ln["link_id"], ln["a_store"], ln["b_store"]
        entry = seen.exports.get(a_label, {}).get(ln["a_fact"]) or {"status": "unknown"}
        recv = seen.states.get(b_label, {}).get(ln["b_fact"]) or {"status": "unknown"}
        a_side, b_side = stores[a_label]["side"], stores[b_label]["side"]
        if entry["status"] == "unsettled" or recv["status"] == "unsettled":
            return  # 8.8: nothing planned for that fact in this run
        if ln["promote"] and self._forget_all(ln, entry, recv, seen, stores, plan):
            return
        a_gone, b_gone = entry["status"] == "forgotten", recv["status"] == "forgotten"
        # forgets first, both directions (12.1)
        if a_gone and b_gone:
            plan.links.append((lid, {"state": "forgotten"}))
            return
        if a_gone or b_gone:
            here, digests, carried = ("a", entry.get("digests", []), ln["a_digests"]) if a_gone else \
                ("b", recv.get("digests", []), ln["b_digests"])
            if ln["kind"] != "own":
                plan.questions.append((f"forget_foreign|{lid}", "forget_foreign", lid, ln["a"], ln["b"], here))
            elif ln["state"] == "merge_question":
                plan.questions.append((f"forget_merged|{lid}", "forget_merged", lid, ln["a"], ln["b"], here))
            elif not set(digests) & set(carried):
                plan.questions.append((f"forget_unconfirmed|{lid}|{here}", "forget_unconfirmed", lid, ln["a"],
                                       ln["b"], here))
            elif a_gone:  # row 16: into the receiver
                identity = {"version_id": ln["agreed_b_version"], "digest": ln["agreed_b_digest"]}
                plan.ops.append(Op(0, "forget", b_label, a_side, f"{ln['a']}@{ln['agreed_a_version']}",
                                   ln["agreed_a_fp"], target=ln["b_fact"], link=lid,
                                   fields={"identity": identity, "expect_group": ln["agreed_b_group"] or []},
                                   detail={"toward": "b"}))
            else:  # row 17: carried back to the source, from the side it was made on
                identity = {"version_id": ln["agreed_a_version"], "digest": ln["agreed_a_digest"]}
                plan.ops.append(Op(0, "forget", a_label, b_side, f"{ln['b']}@{ln['agreed_b_version']}",
                                   ln["agreed_b_fp"], target=ln["a_fact"], link=lid,
                                   fields={"identity": identity, "expect_group": ln["agreed_a_group"] or []},
                                   detail={"toward": "a"}))
            return
        if entry["status"] == "merged_into":  # row 14
            plan.questions.append((f"source_merged|{lid}", "source_merged", lid, ln["a"], entry.get("into"), None))
            plan.links.append((lid, {"state": "merge_question", "reason": "source_merged"}))
            return
        if recv["status"] == "merged":  # row 15: forget the merged fact too?
            plan.questions.append((f"receiver_merged|{lid}", "receiver_merged", lid, ln["b"], recv.get("into"), None))
            plan.links.append((lid, {"state": "merge_question", "reason": "receiver_merged"}))
            return
        if entry["status"] == "unknown" or recv["status"] == "unknown":  # row 20
            plan.links.append((lid, {"state": "frozen", "reason": "unknown"}))
            return
        b_moved = (recv.get("version_id"), recv.get("fingerprint"), recv.get("status")) != (
            ln["agreed_b_version"], ln["agreed_b_fp"], ln["agreed_b_status"])
        if entry["status"] not in ("current", "ended"):  # row 19: excluded, newer_unapproved
            plan.waiting[entry["status"]] += 1
            if b_moved and ln["state"] != "diverged":
                plan.links.append((lid, {"state": "diverged"}))
            return
        a_moved = (entry["version_id"], entry["fingerprint"]) != (ln["agreed_a_version"], ln["agreed_a_fp"])
        if not a_moved:
            if b_moved and ln["state"] != "diverged":  # row 11 (one-way: the receiver sends no text, 3.3)
                plan.links.append((lid, {"state": "diverged"}))
            elif not b_moved and ln["state"] != "active":  # row 12, or the receiver back where it was
                plan.links.append((lid, {"state": "active", "reason": None}))
            return
        if "revision" not in entry and "valid_to_exact" not in entry:  # not sendable, not an end: nothing to carry
            return
        if ln["kind"] != "own":  # row 13: a foreign link carries nothing before the owner answers
            plan.questions.append((f"foreign_change|{lid}|{entry['fingerprint']}", "foreign_change", lid, ln["a"],
                                   ln["b"], None))
            return
        if b_moved:  # rows 9, 10
            found = seen.compares.get(b_label, {}).get(ln["b_fact"])
            if found in ("same", "same_core"):
                plan.links.append((lid, {"adopt": (_a_state(entry, ln["agreed_a_group"]), recv)}))
            else:
                plan.questions.append((f"two_edits|{lid}|{entry['fingerprint']}|{recv.get('fingerprint')}",
                                       "two_edits", lid, ln["a"], ln["b"], found))
            return
        if journal.asked(f"refused|{lid}|{entry['fingerprint']}"):
            return  # this revision was refused there before: the owner's question stands
        if stores[b_label]["role"] == "main":  # moved on into the person's own store: written only by them (8.8)
            plan.questions.append((f"main_change|{lid}|{entry['fingerprint']}", "main_change", lid, ln["a"], ln["b"],
                                   None))
            return
        op = self._change(ln, entry, a_side, b_label)
        if op is not None:
            plan.ops.append(op)

    def _forget_all(self, ln: dict, entry: dict, recv: dict, seen: Seen, stores: dict, plan: Plan) -> bool:
        """13: until step 3 is confirmed, a forget made in any of the three stores — the source, the inbox, the
        main store — forgets the other two copies (T-PRM-04), under the conditions of 12.1. False: none is gone."""
        lid = ln["link_id"]
        peer = seen.states.get(ln["peer_store"], {}).get(ln["peer_fact"]) or {"status": "unknown"}
        copies = copies_of(ln, stores)
        found = {"a": entry, "b": recv, "m": peer}
        gone = {w for w in copies if found[w]["status"] == "forgotten"}
        if not gone:
            return False
        if gone == set(copies):
            plan.links.append((lid, {"state": "forgotten", "reason": None, "promote": None}))
            return True
        if ln["kind"] != "own":
            plan.questions.append((f"forget_foreign|{lid}", "forget_foreign", lid, ln["a"], ln["b"], ",".join(sorted(gone))))
            return True
        confirmed = [w for w in sorted(gone) if set(found[w].get("digests", [])) & set(copies[w]["digests"])]
        if not confirmed:
            plan.questions.append((f"forget_unconfirmed|{lid}|{','.join(sorted(gone))}", "forget_unconfirmed", lid,
                                   ln["a"], ln["b"], ",".join(sorted(gone))))
            return True
        plan.ops += forget_ops(ln, copies, confirmed[0], [w for w in copies if w not in gone])
        return True

    def _change(self, ln: dict, entry: dict, a_side: str, b_label: str) -> Op | None:
        """Rows 3-8 and 21: the operation that brings the receiver from the agreed state to the source's last one.
        An entry without `revision` (an end of the agreed revision: its dates only, 7.2) can be nothing but an end;
        None when it is not one."""
        expect = {"fact_id": ln["b_fact"], "version_id": ln["agreed_b_version"], "fingerprint": ln["agreed_b_fp"],
                  "status": ln["agreed_b_status"]}
        src = f"{ln['a']}@{entry['version_id']}"
        base = dict(dst=b_label, src_side=a_side, src=src, src_fp=entry["fingerprint"], target=ln["b_fact"],
                    expect=expect, link=ln["link_id"], detail={"a": _a_state(entry, ln["agreed_a_group"])})
        rev, earlier = entry.get("revision"), ln["history"][:-1]
        match = next((h for h in reversed(earlier) if (h[0], h[1]) == (entry["version_id"], entry["fingerprint"])),
                     None)
        if match is not None and entry["status"] == "current" and rev is not None:  # row 7: back to one agreed earlier
            return Op(1, "revert", **base, fields={"restore_of": match[2]})
        agreed_now = entry.get("agreed_now")
        if entry["status"] == "ended" and ln["agreed_b_status"] == "current" and \
                entry["core_fingerprint"] == ln["agreed_a_core"]:  # row 5: only the status and dates changed
            dates = rev if rev is not None else entry
            return Op(1, "end", **base, fields={"valid_to": dates["valid_to"],
                                                "valid_to_exact": dates["valid_to_exact"]})
        if rev is None:
            return None
        if ln["agreed_b_status"] == "ended":  # row 6 (and an ended revision changed again: written, then ended)
            return Op(1, "resume", **base, revision=rev)
        return Op(1, "correct" if agreed_now == "corrected" else "change", **base, revision=rev)  # rows 3, 4, 21

    # -- sync ------------------------------------------------------------------------------------------------------

    def sync(self) -> Report:
        report = Report(self.name)
        try:
            with run_lock(self.path):
                with Journal(self.path) as journal:
                    self._sync(journal, report)
        except Busy:
            report.code = "busy"
        return report

    def _sync(self, journal: Journal, report: Report) -> None:
        pair = journal.pair()
        stores = {s["label"]: s for s in journal.stores()}
        if pair["frozen"]:
            return self._frozen(journal, stores, pair, report)
        run = journal.start_run(pair["generation"])
        ctx = _Run(self, journal, stores, pair, run, report)
        try:
            ctx.go()
        finally:
            journal.finish_run(run, report.code, {"operations": report.operations, **report.results})

    def _frozen(self, journal: Journal, stores: dict, pair: dict, report: Report) -> None:
        """Nothing is applied (10.3). The forgets that wait are marked `forget_pending` for status, from read paths
        only."""
        report.code = "frozen"
        report.lines.append(f"frozen: {pair['frozen_reason']} ({pair['frozen_store']})")
        bases = {label: s["base_id"] for label, s in stores.items()}
        if not all(bases.values()):
            return
        seen = self._observe(journal, stores, bases, pair["generation"])
        plan = self._plan(journal, stores, bases, seen, pair["directions"])
        for op in plan.ops:
            if op.kind == "forget":
                journal.set_link(op.link, state="forget_pending", reason="frozen")
                report.lines.append(f"forget pending: {op.line(bases)}")

    # -- --dry-run (9.3) ---------------------------------------------------------------------------------------

    def dry_run(self) -> Report:
        """Read only: no lock file, no identify, no begin_run, the journal opened mode=ro; each store's header read
        through export and lookup and compared with the journal; the plan printed as kinds, addresses and codes."""
        report = Report(self.name, code="dry_run")
        with Journal(self.path, readonly=True) as journal:
            pair = journal.pair()
            stores = {s["label"]: s for s in journal.stores()}
            bases = {label: s["base_id"] for label, s in stores.items()}
            if pair["frozen"]:
                report.lines.append(f"frozen: {pair['frozen_reason']} ({pair['frozen_store']})")
            seen = self._observe(journal, stores, bases, pair["generation"])
            for label, code in seen.unreadable.items():
                report.lines.append(f"store {label}: {code}")
            for label, store in stores.items():
                head = self._header(store, bases[label], pair["generation"])
                if isinstance(head, str):
                    report.lines.append(f"store {label}: {head}")
                    continue
                marks = []
                if head["epoch"] != store["epoch"]:
                    marks.append(f"epoch {head['epoch']} (journal {store['epoch']})")
                if head["generation"] not in (0, pair["generation"]):
                    marks.append(f"generation {head['generation']} (journal {pair['generation']})")
                if store["last_op"] and head["last_op"] is None:
                    marks.append("receipts missing")
                report.lines.append(f"store {label}: {head['base_id'] or 'not identified'}"
                                    + (f": {', '.join(marks)}" if marks else ""))
            pending = journal.intents("sent")
            if pending:
                report.lines.append(f"{len(pending)} operations of unknown outcome would be looked up first")
            plan = self._plan(journal, stores, bases, seen, pair["directions"])
            report.plan = [op.line(bases) for op in plan.ops]
            report.plan += [f"question {q[1]} {q[3]} {q[4]}" + (f" {q[5]}" if q[5] else "") for q in plan.questions]
            report.plan += [f"link {journal.link(lid)['a']} {f.get('state', 'agreed')}" for lid, f in plan.links]
            for status, n in sorted(plan.waiting.items()):
                report.lines.append(f"held back: {status} {n}")
        return report

    def _header(self, store: dict, base: str | None, generation: int) -> dict | str:
        """A store's header through a read path: a lookup of nothing in particular (fact 1) names the store."""
        if not Path(store["path"]).exists() and store["role"] == "receiver" and base is None:
            return {"base_id": None, "epoch": 0, "generation": 0, "last_op": None}  # made by the first run
        got = self._read(store, base, "lookup", generation=generation, items=[{"target": 1}])
        return got

    # -- status (9.3, 10.3) ---------------------------------------------------------------------------------------

    def status(self) -> str:
        with Journal(self.path, readonly=True) as journal:
            pair = journal.pair()
            out = [f"pair {self.name}: generation {pair['generation']}, " + ", ".join(pair["directions"])]
            out.append(f"frozen: {pair['frozen_reason']} ({pair['frozen_store']})" if pair["frozen"] else "frozen: no")
            for s in journal.stores():
                out.append(f"store {s['label']}: {s['side']} {s['role']}, {s['base_id'] or 'not identified'}, "
                           f"epoch {s['epoch']}")
            links = journal.links()
            states = Counter(ln["state"] for ln in links)
            out.append("links: " + (", ".join(f"{k} {n}" for k, n in sorted(states.items())) or "none"))
            for ln in links:
                if ln["promote"] and ln["state"] in LIVE:
                    out.append(f"  promote {ln['promote']} {ln['b']} -> {ln['peer']}")
                if ln["state"] in ("forget_pending", "frozen", "diverged", "merge_question"):
                    out.append(f"  {ln['state']} {ln['a']} {ln['b']}" + (f" {ln['reason']}" if ln["reason"] else ""))
            sent = journal.intents("sent")
            if sent:
                out.append(f"unknown outcome: {len(sent)} operations")
            for c in journal.cleanups():
                out.append(f"cleanup pending: {c['address']} file rewrite pending")
            questions = journal.questions()
            out.append(f"questions: {len(questions)}")
            for q in questions:
                out.append(f"  {q['kind']} {q['a'] or '-'} {q['b'] or '-'}" + (f" {q['code']}" if q["code"] else ""))
        return "\n".join(out) + "\n"

    # -- rebind (10.4) --------------------------------------------------------------------------------------------

    def rebind(self) -> Report:
        report = Report(self.name)
        try:
            with run_lock(self.path), Journal(self.path) as journal:
                self._rebind(journal, report)
        except Busy:
            report.code = "busy"
        return report

    def _rebind(self, journal: Journal, report: Report) -> None:
        """Generation + 1 with a new pair key; each store's first begin_run of it carries `last_op` null and the
        store's current epoch; the links are verified again by version and digest, the others become `unlinked`
        (their facts are candidates again). No forget is carried by the re-bind itself."""
        pair = journal.pair()
        stores = {s["label"]: s for s in journal.stores()}
        generation, key = pair["generation"] + 1, secrets.token_hex(32)
        heads = {}
        for label, store in stores.items():
            got = self._ask(store, {"op": "identify", **({"create": True} if store["role"] == "receiver" else {})})
            if isinstance(got, transport.TransportFailed) or got.error:
                report.code = got.code if isinstance(got, transport.TransportFailed) else got.error
                report.lines.append(f"store {label}: {report.code}")
                return
            heads[label] = got.document
        found = [h["base_id"] for h in heads.values()]
        if len(set(found)) != len(found):
            report.code = "same_store"
            return
        run = journal.start_run(generation)
        for label, store in stores.items():
            head = heads[label]
            base, epoch = head["base_id"], head["epoch"]
            oid = bs.run_op_id(bytes.fromhex(key), generation, base, epoch + 1)
            journal.put_intent(oid, run=run, kind="begin_run", store=label, src=None, dst=base, link_id=None,
                               expect={"expect_epoch": epoch}, detail={}, state="sent")
            got = self._ask(store, {"op": "apply", "generation": generation, "epoch": epoch + 1,
                                    "src_side": "holomem", "dst_base": base,
                                    "ops": [{"op_id": oid, "kind": "begin_run", "expect_epoch": epoch, "last_op": None}]})
            result = _first_result(got)
            if result not in ("epoch", "repeat"):
                report.code = result
                report.lines.append(f"store {label}: {result}")
                journal.finish_run(run, result, {})
                return
            journal.set_intent(oid, "confirmed", "epoch")
            journal.set_store(label, base_id=base, epoch=epoch + 1, last_op=oid)
        journal.set_pair(generation=generation, pair_key=key, frozen=0, frozen_reason=None, frozen_store=None)
        for intent in journal.intents("sent"):
            journal.set_intent(intent["op_id"], "void", "rebind")
        journal.close_questions("rebind")
        bases = {label: heads[label]["base_id"] for label in stores}
        kept = dropped = 0
        for ln in journal.links():
            if ln["state"] not in LIVE:
                continue
            if self._verified(ln, stores, bases, generation):
                kept += 1
                journal.set_link(ln["link_id"], a=f"{bases[ln['a_store']]}:{ln['a_fact']}",
                                 b=f"{bases[ln['b_store']]}:{ln['b_fact']}")
            else:
                dropped += 1
                journal.set_link(ln["link_id"], state="unlinked", reason="rebind")
        journal.finish_run(run, "rebind", {"kept": kept, "unlinked": dropped})
        report.code = "ok"
        report.lines.append(f"generation {generation}: links kept {kept}, unlinked {dropped}")

    def _verified(self, ln: dict, stores: dict, bases: dict, generation: int) -> bool:
        """10.4: in each store the version the link agreed is still the fact's, with the digest the link holds."""
        a_store, b_store = stores[ln["a_store"]], stores[ln["b_store"]]
        got = self._read(a_store, bases[ln["a_store"]], "export", generation=generation, linked=[
            {"fact_id": ln["a_fact"], "agreed_version": ln["agreed_a_version"], "agreed_fingerprint": ln["agreed_a_fp"],
             "agreed_core_fingerprint": ln["agreed_a_core"]}])
        if isinstance(got, str):
            return False
        entry = got["facts"][0]
        if entry["status"] in ("current", "ended") and entry["version_id"] == ln["agreed_a_version"]:
            a_ok = entry["digest"] == ln["agreed_a_digest"]
        else:  # moved on: the agreed version must still be in its history (its digest is not on a read path)
            a_ok = entry.get("agreed_now") not in (None, "gone")
        if not a_ok:
            return False
        items = [{"target": ln["b_fact"]}] + ([{"op_id": ln["last_op_b"]}] if ln["last_op_b"] else [])
        got = self._read(b_store, bases[ln["b_store"]], "lookup", generation=generation, items=items)
        if isinstance(got, str):
            return False
        now, *receipt = got["items"]
        agreed = (ln["agreed_b_version"], ln["agreed_b_digest"])
        if receipt and receipt[0]["receipt"] and "target" in receipt[0]["receipt"]:
            snap = receipt[0]["receipt"]["target"]
            if (snap.get("version_id"), snap.get("digest")) == agreed:
                return True
        state = now["state"]
        return (state.get("version_id"), state.get("digest")) == agreed


def copies_of(ln: dict, stores: dict) -> dict:
    """The copies of a link whose promote is under way (13): the source (a), the inbox (b), the main store (m) —
    each with its store, fact, the address and version it was last agreed at, the hashes a forget names, and the
    side a forget made there comes from."""
    peer = ln["peer_state"] or {}
    return {
        "a": {"store": ln["a_store"], "fact": ln["a_fact"], "address": ln["a"], "version": ln["agreed_a_version"],
              "fp": ln["agreed_a_fp"], "digest": ln["agreed_a_digest"], "group": ln["agreed_a_group"] or [],
              "digests": ln["a_digests"], "side": stores[ln["a_store"]]["side"]},
        "b": {"store": ln["b_store"], "fact": ln["b_fact"], "address": ln["b"], "version": ln["agreed_b_version"],
              "fp": ln["agreed_b_fp"], "digest": ln["agreed_b_digest"], "group": ln["agreed_b_group"] or [],
              "digests": ln["b_digests"], "side": stores[ln["b_store"]]["side"]},
        "m": {"store": ln["peer_store"], "fact": ln["peer_fact"], "address": ln["peer"], "version": peer.get("version_id"),
              "fp": peer.get("fingerprint"), "digest": peer.get("digest"), "group": peer.get("group") or [],
              "digests": [peer["digest"]] if peer.get("digest") else [], "side": "holomem"},
    }


def forget_ops(ln: dict, copies: dict, origin: str, towards: list[str]) -> list[Op]:
    """A forget made at the copy *origin*, carried to each of *towards* (12.2: the identity is the version the
    link agreed there with its digest in that store's key; the merge group as agreed)."""
    made = copies[origin]
    return [Op(0, "forget", copies[w]["store"], made["side"], f"{made['address']}@{made['version']}", made["fp"],
               target=copies[w]["fact"], link=ln["link_id"],
               fields={"identity": {"version_id": copies[w]["version"], "digest": copies[w]["digest"]},
                       "expect_group": copies[w]["group"]},
               detail={"toward": w, "all": sorted(towards)}) for w in towards]


def promote_step(ln: dict, bases: dict) -> Op | None:
    """The step after the last one confirmed (13): bind after add, clear after bind."""
    expect, ops = ln["promote_expect"], ln["promote_ops"] or {}
    src = f"{ln['b']}@{expect['version_id']}"
    if ln["promote"] == "added":
        main = f"{ln['peer']}@{ln['peer_state']['version_id']}"
        return Op(3, "promote_bind", ln["b_store"], "holomem", src, expect["fingerprint"], target=ln["b_fact"],
                  expect=expect, fields={"main": main, "main_op": ops["add"]}, link=ln["link_id"])
    if ln["promote"] == "bound":
        return Op(3, "promote_clear", ln["b_store"], "holomem", src, expect["fingerprint"], target=ln["b_fact"],
                  expect=expect, fields={"bind_op": ops["bind"]}, link=ln["link_id"])
    return None


def _a_state(entry: dict, group) -> dict:
    """The source's side of an agreed state (text-free)."""
    return {"version_id": entry["version_id"], "fingerprint": entry["fingerprint"],
            "core": entry["core_fingerprint"], "status": entry["status"], "digest": entry["digest"],
            "group": list(group or [])}


def _first_result(got) -> str:
    if isinstance(got, transport.TransportFailed):
        return got.code
    if got.error:
        return got.error
    return got.document["results"][0]["result"]


class _Run:
    """One `holomem bridge sync` of a pair that is not frozen (9.3 steps 2-9)."""

    def __init__(self, orch: Orchestrator, journal: Journal, stores: dict, pair: dict, run: int, report: Report):
        self.orch, self.journal, self.stores, self.pair, self.run, self.report = orch, journal, stores, pair, run, report
        self.generation = pair["generation"]
        self.key = bytes.fromhex(pair["pair_key"])
        self.bases: dict[str, str] = {}
        self.epochs: dict[str, int] = {}
        self.fresh: set[str] = set()  # addresses forgotten by this run's own operations
        self.forgot: dict[int, set[str]] = {}  # link -> copies forgotten by this run (a promote under way)

    def stop(self, code: str, label: str | None = None) -> None:
        self.report.code = code
        if label:
            self.report.lines.append(f"store {label}: {code}")

    def freeze(self, code: str, label: str) -> None:
        """10.2: the pair stops; only a re-bind (10.4) starts it again."""
        self.journal.freeze(code, label)
        self.journal.ask(f"rebind|{label}|{code}", "rebind", a=label, code=code, run=self.run)
        self.report.questions.append(f"rebind {label} {code}")
        self.stop("frozen", None)
        self.report.lines.append(f"frozen: {code} ({label})")

    def go(self) -> None:
        if not self.identify() or not self.begin():
            return
        self.recover()
        if self.report.code != "ok":
            return
        seen = self.orch._observe(self.journal, self.stores, self.bases, self.generation)
        for label, code in seen.unreadable.items():
            return self.stop(code, label)
        plan = self.orch._plan(self.journal, self.stores, self.bases, seen, self.pair["directions"])
        for key, kind, lid, a, b, code in plan.questions:
            if self.journal.ask(key, kind, link_id=lid, a=a, b=b, code=code, run=self.run):
                self.report.questions.append(f"{kind} {a} {b}" + (f" {code}" if code else ""))
        for lid, fields in plan.links:
            if "adopt" in fields:  # row 10: both changed alike; each side keeps its own dates
                a_state, b_state = fields["adopt"]
                self.adopt(self.journal.link(lid), a_state, b_state, None)
            else:
                self.journal.set_link(lid, **fields, updated_run=self.run)
        for status, n in sorted(plan.waiting.items()):
            self.report.lines.append(f"held back: {status} {n}")
        for op in plan.ops:
            if not self.send(op):
                return
        self.cleanup()

    # -- step 2: identify ------------------------------------------------------------------------------------------

    def identify(self) -> bool:
        """Bound stores are checked by a read path naming their identity, so another file at a bound path is never
        written (3.1); unbound ones get `identify` (a receiving store: with `create`, after the same_store check)."""
        found: dict[str, dict] = {}
        for label, store in self.stores.items():
            if store["base_id"]:
                got = self.orch._header(store, store["base_id"], self.generation)
                if got == "wrong_store":
                    self.freeze("wrong_store", label)
                    return False
            else:
                creating = store["role"] == "receiver" and not Path(store["path"]).exists()
                got = self.orch._ask(store, {"op": "identify", **({"create": True} if creating else {})})
                got = got.code if isinstance(got, transport.TransportFailed) else (got.error or got.document)
            if isinstance(got, str):
                self.stop(got, label)
                return False
            found[label] = got
        ids = [h["base_id"] for h in found.values()]
        if len(set(ids)) != len(ids):  # two ends, or two sources, are one file (T-ID-02): nothing bound, no write
            self.stop("same_store")
            return False
        for label, head in found.items():
            store = self.stores[label]
            if store["role"] == "receiver" and not store["base_id"]:
                got = self.orch._ask(store, {"op": "identify", "create": True})  # the role, now that it is known
                if isinstance(got, transport.TransportFailed) or got.error:
                    self.stop(got.code if isinstance(got, transport.TransportFailed) else got.error, label)
                    return False
            if not store["base_id"]:
                self.journal.set_store(label, base_id=head["base_id"])
                store["base_id"] = head["base_id"]
            self.bases[label] = head["base_id"]
        return True

    # -- step 3: begin_run -----------------------------------------------------------------------------------------

    def begin(self) -> bool:
        for label, store in self.stores.items():
            base, expect = self.bases[label], store["epoch"]
            oid = bs.run_op_id(self.key, self.generation, base, expect + 1)
            self.journal.put_intent(oid, run=self.run, kind="begin_run", store=label, src=None, dst=base, link_id=None,
                                    expect={"expect_epoch": expect}, detail={}, state="sent")
            got = self.orch._ask(store, {"op": "apply", "generation": self.generation, "epoch": expect + 1,
                                         "src_side": "holomem", "dst_base": base, "ops": [
                                             {"op_id": oid, "kind": "begin_run", "expect_epoch": expect,
                                              "last_op": store["last_op"]}]})
            result = _first_result(got)
            if result == "repeat":  # the answer of an earlier begin_run was lost: it set expect + 1 (8.8)
                result = got.document["results"][0]["then"]["result"]
            if result == "epoch":
                self.journal.set_intent(oid, "confirmed", "epoch")
                self.journal.set_store(label, epoch=expect + 1, last_op=oid)
                store["epoch"], store["last_op"] = expect + 1, oid
                self.epochs[label] = expect + 1
                continue
            if result in FREEZES:
                self.journal.set_intent(oid, "refused", result)
                self.freeze(result, label)
            else:  # no answer, or the store not usable: the run stops, the intent stays sent
                self.stop(result, label)
            return False
        return True

    # -- step 4: recovery (9.5) ------------------------------------------------------------------------------------

    def recover(self) -> None:
        """Each intent a lost answer left `sent` is looked up by its own op_id, even if its target changed or went
        since: a receipt settles it exactly as its answer would have (the receipt's target is the agreed state);
        none means it never happened (`void`), and the plan of this run starts from what the stores say now."""
        by_store: dict[str, list[dict]] = {}
        for intent in self.journal.intents("sent") + self.journal.intents("planned"):
            if intent["kind"] == "begin_run":
                self.journal.set_intent(intent["op_id"], "void", "superseded")
                continue
            if intent["state"] == "planned":  # recorded, never sent
                self.journal.set_intent(intent["op_id"], "void", "not_sent")
                continue
            by_store.setdefault(intent["store"], []).append(intent)
        for label, intents in by_store.items():
            got = self.orch._read(self.stores[label], self.bases[label], "lookup", generation=self.generation,
                                  items=[{"op_id": i["op_id"]} for i in intents])
            if isinstance(got, str):
                return self.stop(got, label)
            for intent, item in zip(intents, got["items"]):
                receipt = item["receipt"]
                if receipt is None:
                    self.journal.set_intent(intent["op_id"], "void", "no_receipt")
                    continue
                self.settle(intent, receipt["result"], receipt.get("target"), {}, live=False)

    # -- step 7: send and settle -----------------------------------------------------------------------------------

    def op_id(self, op: Op) -> str:
        dst_base = self.bases[op.dst]
        src_base, _, rest = op.src.partition(":")
        fact, _, version = rest.partition("@")
        if op.kind in ("add", "promote_add"):
            expected = None
        elif op.kind == "forget":
            ident = op.fields["identity"]
            expected = f"{dst_base}:{op.target}@{ident['version_id']}|{ident['digest']}"
        else:
            expected = f"{dst_base}:{op.target}@{op.expect['version_id']}|{op.expect['fingerprint']}"
        return bs.op_id(self.key, self.generation, self.epochs[op.dst], src_base, dst_base, int(fact), int(version),
                        op.src_fp, op.kind, expected)

    def send(self, op: Op) -> bool:
        """One operation, one request: recorded `planned` then `sent` before it leaves, settled from the answer.
        False when the run must stop (no answer, the pair frozen)."""
        oid = self.op_id(op)
        dst_base = self.bases[op.dst]
        wire = {"op_id": oid, "kind": op.kind, "src": op.src, "src_fingerprint": op.src_fp}
        for name in ("target", "expect", "revision"):
            if getattr(op, name) is not None:
                wire[name] = getattr(op, name)
        wire.update(op.fields)
        detail = {**op.detail, "src_side": op.src_side, "src": op.src, "src_fp": op.src_fp}
        if op.kind == "forget":
            detail.update(op.fields)
        intent = dict(op_id=oid, run=self.run, kind=op.kind, store=op.dst, src=op.src,
                      dst=f"{dst_base}:{op.target}" if op.target is not None else dst_base, link_id=op.link,
                      expect=op.expect or op.fields.get("identity"), detail=detail)
        self.journal.put_intent(**intent, state="planned")
        self.journal.set_intent(oid, "sent")
        self.report.kinds[op.kind] += 1
        got = self.orch._ask(self.stores[op.dst], {"op": "apply", "generation": self.generation,
                                                   "epoch": self.epochs[op.dst], "src_side": op.src_side,
                                                   "dst_base": dst_base, "ops": [wire]})
        if isinstance(got, transport.TransportFailed):
            self.stop("transport_failed", op.dst)  # the intent stays sent: looked up next run (9.5)
            return False
        if got.error:
            if got.error == "wrong_store":
                self.journal.set_intent(oid, "refused", "wrong_store")
                self.freeze("wrong_store", op.dst)
            elif got.error in UNUSABLE:  # an exception inside: the outcome is unknown, the intent stays sent
                self.stop(got.error, op.dst)
            else:
                self.journal.set_intent(oid, "refused", got.error)
                self.report.results[got.error] += 1
                return True
            return False
        answer = got.document["results"][0]
        result, target = answer["result"], answer.get("target")
        if result == "repeat":  # 8.5: what happened then; the agreed state is the receipt's
            result, target = answer["then"]["result"], answer["then"].get("target")
        self.report.results[result] += 1
        if result in FREEZES:
            self.journal.set_intent(oid, "refused", result)
            self.freeze(result, op.dst)
            return False
        if result == "bad_request":  # a value the store refused: no receipt, planned again next run (8.8)
            self.journal.set_intent(oid, "refused", result)
            return True
        self.journal.set_store(op.dst, last_op=oid)  # its receipt is there now
        stored = {**intent, "detail": detail}
        self.settle(stored, result, target, answer, live=True)
        if op.kind.startswith("promote_") or (op.kind == "forget" and "all" in op.detail):
            return self.after_promote(op, result)
        if op.kind == "add" and result == "exists" and target is not None:  # row 1: name it as the copy
            follow = Op(2, "link", op.dst, op.src_side, op.src, op.src_fp, target=target["fact_id"],
                        expect={k: target[k] for k in ("fact_id", "version_id", "fingerprint", "status")},
                        revision=op.revision, detail=op.detail)
            return self.send(follow)
        return True

    def settle(self, intent: dict, result: str, target: dict | None, answer: dict, *, live: bool) -> None:
        """An operation's outcome into the journal: from its answer, or from its receipt after a lost answer."""
        oid, kind, detail = intent["op_id"], intent["kind"], intent["detail"]
        self.journal.set_intent(oid, "confirmed" if result in DONE else "refused", result)
        if "cleanup" in detail:  # a retried file rewrite: its row stays pending until a rewrite is reported done
            return
        if kind in ("add", "link"):
            address = f"{self.bases[detail['a_store']]}:{detail['a_fact']}"
            if result in ("added", "linked") and target is not None:
                b_store = intent["store"]
                b = f"{self.bases[b_store]}:{target['fact_id']}"
                lid = self.journal.add_link(a=address, b=b, a_store=detail["a_store"], b_store=b_store,
                                            a_fact=detail["a_fact"], b_fact=target["fact_id"], origin_a=address,
                                            origin_b=b, kind="own" if kind == "add" else "foreign", state="active",
                                            updated_run=self.run)
                self.adopt(self.journal.link(lid), detail["a"], target, oid)
            elif result not in ("exists", "changed_since"):  # row 2: refused there; nothing written
                key = f"add|{address}|{detail['a']['fingerprint']}"
                if self.journal.ask(key, "add_refused", a=address, b=self.bases[intent["store"]], code=result,
                                    run=self.run):
                    self.report.questions.append(f"add_refused {address} {result}")
            return
        ln = self.journal.link(intent["link_id"])
        if kind.startswith("promote_"):
            return self.settle_promote(ln, intent, result, target, live=live)
        if kind == "forget" and "all" in detail and result in ("forgotten", "already"):
            done = self.forgot.setdefault(ln["link_id"], set())
            done.add(detail["toward"])
            final = done >= set(detail["all"])
            self.journal.set_link(ln["link_id"], state="forgotten" if final else "forget_pending",
                                  promote=None if final else ln["promote"], reason=None, updated_run=self.run)
            self.note_cleanup(intent, answer.get("scrub") or ("unknown" if live else "pending"), live)
            return
        if kind == "forget":
            if result in ("forgotten", "already"):
                self.journal.set_link(ln["link_id"], state="forgotten", reason=None, updated_run=self.run)
                # after a lost answer the rewrite's outcome is unknown: retried below (12.4)
                self.note_cleanup(intent, answer.get("scrub") or ("unknown" if live else "pending"), live)
            else:
                if self.journal.ask(f"forget|{ln['link_id']}|{result}", "forget_refused", link_id=ln["link_id"],
                                    a=ln["a"], b=ln["b"], code=result, run=self.run):
                    self.report.questions.append(f"forget_refused {ln['a']} {ln['b']} {result}")
            return
        if result in DONE:
            self.adopt(ln, detail["a"], target, oid)
        elif result in ("exists", "forgotten_here", "past_version_here", "merged_here", "screened",
                        "not_same_text"):
            if self.journal.ask(f"refused|{ln['link_id']}|{detail['a']['fingerprint']}", "refused",
                                link_id=ln["link_id"], a=ln["a"], b=ln["b"], code=result, run=self.run):
                self.report.questions.append(f"refused {ln['a']} {ln['b']} {result}")
        # changed_since, target_merged, target_forgotten: the receiver moved; the next run sees where it is

    def settle_promote(self, ln: dict, intent: dict, result: str, target: dict | None, *, live: bool) -> None:
        """13: the link records each confirmed step; after step 3 it names the main copy (its agreed state is
        step 1's receipt), `origin_b` keeping the inbox address. A refusal is a question for the owner."""
        kind, oid, lid = intent["kind"], intent["op_id"], ln["link_id"]
        ops = dict(ln["promote_ops"] or {})
        if kind == "promote_add" and result == "added":
            store = intent["store"]
            self.journal.set_link(lid, promote="added", peer=f"{self.bases[store]}:{target['fact_id']}",
                                  peer_store=store, peer_fact=target["fact_id"], peer_state=target,
                                  promote_expect=intent["detail"]["expect"], promote_ops={"add": oid},
                                  updated_run=self.run)
        elif kind == "promote_bind" and result == "bound":
            self.journal.set_link(lid, promote="bound", promote_ops={**ops, "bind": oid}, updated_run=self.run)
        elif kind == "promote_clear" and result in ("moved", "already"):
            peer = ln["peer_state"]
            self.journal.set_link(
                lid, b=ln["peer"], b_store=ln["peer_store"], b_fact=ln["peer_fact"], agreed_b_version=peer["version_id"],
                agreed_b_fp=peer["fingerprint"], agreed_b_status=peer["status"], agreed_b_digest=peer["digest"],
                agreed_b_group=peer.get("group", []), b_digests=sorted(set(ln["b_digests"]) | {peer["digest"]}),
                history=[[ln["agreed_a_version"], ln["agreed_a_fp"], peer["version_id"], peer["fingerprint"]]],
                last_op_b=ops.get("add"), peer=None, peer_store=None, peer_fact=None, peer_state=None, promote=None,
                promote_expect=None, promote_ops=None, updated_run=self.run)
        elif result == "user_forgotten":  # the owner forgot the inbox copy: that forget goes on (T-PRM-03)
            pass  # planned at once by after_promote, or by the next run's forgets (the inbox copy is gone)
        else:  # exists / forgotten_here / ... at step 1, changed_since or not_approved at steps 2-3
            expect = intent["detail"].get("expect") or ln["promote_expect"] or {}
            if self.journal.ask(f"promote|{lid}|{expect.get('fingerprint')}", "promote_refused", link_id=lid, a=ln["b"],
                                b=ln["peer"], code=result, run=self.run):
                self.report.questions.append(f"promote_refused {ln['b']} {result}")

    def after_promote(self, op: Op, result: str) -> bool:
        """The next step at once (13), or, after `user_forgotten`, the forgets of the other two copies."""
        ln = self.journal.link(op.link)
        if op.kind == "forget":
            return True
        if result == "user_forgotten":
            for follow in forget_ops(ln, copies_of(ln, self.stores), "b", ["m", "a"]):
                if not self.send(follow):
                    return False
            return True
        follow = promote_step(ln, self.bases) if result in ("added", "bound") else None
        return self.send(follow) if follow is not None else True

    def adopt(self, ln: dict, a: dict, b: dict, oid: str | None) -> None:
        """The agreed state of a link (9.4): the source's state the operation stood for, and the target as the
        receipt (the answer) gives it after the operation; digests of every revision carried kept (12.1)."""
        history = [h for h in ln["history"] if (h[0], h[1]) != (a["version_id"], a["fingerprint"])]
        history.append([a["version_id"], a["fingerprint"], b.get("version_id"), b.get("fingerprint")])
        fields = dict(agreed_a_version=a["version_id"], agreed_a_fp=a["fingerprint"], agreed_a_core=a["core"],
                      agreed_a_status=a["status"], agreed_a_digest=a["digest"], agreed_a_group=a.get("group", []),
                      agreed_b_version=b.get("version_id"), agreed_b_fp=b.get("fingerprint"),
                      agreed_b_status=b.get("status"), agreed_b_digest=b.get("digest"),
                      agreed_b_group=b.get("group", []),
                      a_digests=sorted(set(ln["a_digests"]) | {a["digest"]}),
                      b_digests=sorted(set(ln["b_digests"]) | ({b["digest"]} if b.get("digest") else set())),
                      history=history, state="active", reason=None, updated_run=self.run)
        if oid is not None:
            fields["last_op_b"] = oid
        self.journal.set_link(ln["link_id"], **fields)

    # -- step 8: cleanup (12.4) ------------------------------------------------------------------------------------

    def note_cleanup(self, intent: dict, scrub: str, live: bool) -> None:
        """A forget done: its file rewrite kept in `pending_cleanup` while it is pending (12.4). `unknown`: the
        store did not say (another side's endpoint); nothing to retry then."""
        detail = intent["detail"]
        if scrub == "pending":
            self.journal.add_cleanup(intent["store"], intent["dst"], {
                "src": detail["src"], "src_fp": detail["src_fp"], "src_side": detail["src_side"],
                "identity": detail["identity"], "expect_group": detail["expect_group"]}, "pending", self.run)
        if live:
            self.fresh.add(intent["dst"])
            self.report_cleanup(intent["dst"], scrub)

    def report_cleanup(self, address: str, scrub: str) -> None:
        """Four states, each its own (12.4, T-CLN-02): the last two are each side's own maintenance."""
        self.report.cleanup += [f"cleanup {address}:", "  fact deleted: done", f"  file rewritten: {scrub}",
                                "  backup history: left to the side's maintenance",
                                "  dream caches: left to the side's maintenance"]

    def cleanup(self) -> None:
        """Every forget whose file rewrite is still pending is asked again: a forget of the gone fact answers
        `already` and retries the rewrite (holomem: every writer open retries it as well)."""
        for row in self.journal.cleanups():
            if row["address"] in self.fresh:
                continue  # forgotten by this very run: its rewrite was just tried
            label, detail = row["store"], row["detail"]
            target = int(row["address"].rpartition(":")[2])
            op = Op(0, "forget", label, detail["src_side"], detail["src"], detail["src_fp"], target=target,
                    fields={"identity": detail["identity"], "expect_group": detail["expect_group"]})
            oid = self.op_id(op)
            wire = {"op_id": oid, "kind": "forget", "src": op.src, "src_fingerprint": op.src_fp, "target": target,
                    **op.fields}
            self.journal.put_intent(oid, run=self.run, kind="forget", store=label, src=op.src, dst=row["address"],
                                    link_id=None, expect=detail["identity"], detail={"cleanup": row["cleanup_id"]},
                                    state="sent")
            got = self.orch._ask(self.stores[label], {"op": "apply", "generation": self.generation,
                                                      "epoch": self.epochs[label], "src_side": op.src_side,
                                                      "dst_base": self.bases[label], "ops": [wire]})
            if isinstance(got, transport.TransportFailed) or got.error:
                continue  # stays sent and pending: looked up and retried next run
            answer = got.document["results"][0]
            self.journal.set_intent(oid, "confirmed" if answer["result"] in DONE else "refused", answer["result"])
            self.journal.set_store(label, last_op=oid)
            scrub = answer.get("scrub", "pending")
            if answer["result"] in ("already", "forgotten") and scrub == "done":
                self.journal.set_cleanup(row["cleanup_id"], "done")
            self.report_cleanup(row["address"], scrub)


def main(args) -> int:
    """`holomem bridge sync|status|rebind|pair-add`: kinds, addresses and codes on stdout, as UTF-8 bytes; the owner's
    `candidates|show|resolve` are `approvals.main` (phase F5)."""
    if args.bridge_command in ("candidates", "show", "resolve"):
        from .approvals import main as approvals_main

        return approvals_main(args)
    if args.bridge_command in ("setup", "check"):
        from .guide import main as guide_main

        return guide_main(args)
    out = sys.stdout.buffer
    try:
        if args.bridge_command == "pair-add":
            config = json.loads(Path(args.config).read_text(encoding="utf-8"))
            create_pair(args.pair, config.get("stores") or [], config.get("directions") or [],
                        move_after_days=config.get("move_after_days"))
            out.write(f"pair {args.pair}: made\n".encode("utf-8"))
            return 0
        orch = Orchestrator(args.pair)
        if args.bridge_command == "status":
            out.write(orch.status().encode("utf-8"))
            return 0
        report = orch.rebind() if args.bridge_command == "rebind" else (
            orch.dry_run() if args.dry_run else orch.sync())
    except PairError as error:
        out.write(f"pair {args.pair}: {error.code}\n".encode("utf-8"))
        return 2
    except (OSError, ValueError):
        out.write(f"pair {args.pair}: bad_config\n".encode("utf-8"))
        return 2
    out.write(report.text().encode("utf-8"))
    return report.exit_code
