"""Setting up and looking at a pair of the fact bridge (docs/bridge.md 9.3, phase F7): `holomem bridge setup` and
`holomem bridge check <pair>`, and the one-line hint `holomem status` gives a newcomer.

- `check` opens every local store of the pair read-only (SQLite `mode=ro`) and the journal read-only, and prints each
  store's role, plugin and history versions, `base_id` (or `none`), epochs against the journal, the pair's rules (their
  keys: the names the owner excluded, 14) and the decisions' counts; then link counts by state, moves under way,
  pending forgets and cleanup, open questions. A store reached over ssh is read through `lookup`, a read path of the
  endpoint (2.7). No fact text, no write (T-CHK-01, T-APR-07).
- `setup` asks where each agent runs (or takes flags: `--layout 1|2`, …) and prints the commands and the JSON
  configuration for `holomem bridge pair-add` of that install. It writes nothing anywhere (T-CHK-02).
- the hint: one line in `holomem status`, once per holomem home, while no pair exists; `bridge_hint = false` in
  config.toml turns it off.
"""
from __future__ import annotations

import json
import os
import shlex
import sqlite3
import sys
from collections import Counter
from pathlib import Path

from .. import __version__
from ..engine.home import home
from . import transport
from .journal import Journal
from .orchestrator import PROTOCOL, PairError, _endpoint, default_call, inbox_path, journal_path

ROLE_NAMES = {("holomem", "source"): "source (holomem)", ("holomem", "receiver"): "inbox (holomem)",
              ("holomem", "main"): "main store (holomem)", ("hermes", "source"): "source (Hermes)",
              ("hermes", "receiver"): "received store (Hermes)"}
HINT_MARK = "bridge-hint-shown"  # in holomem's home: the hint was given once
HINT = ("fact bridge: this memory can exchange chosen facts with a Hermes agent's memory, each fact approved by you; "
        "`holomem bridge setup` shows how (once; bridge_hint = false in config.toml keeps this line away)")


# -- check --------------------------------------------------------------------------------------------------------------

def _meta_ro(path: Path, pair: str) -> dict | None:
    """The store's meta and bridge rows, read through a read-only connection; None when there is no such store."""
    if not path.is_file():
        return None
    try:
        con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        rules = con.execute("SELECT direction, kind, value_key FROM bridge_rules WHERE pair = ? ORDER BY direction, "
                            "kind, value_key", (pair,)).fetchall() if "bridge_rules" in tables else []
        decisions = dict(con.execute("SELECT decision, COUNT(*) FROM bridge_approvals WHERE pair = ? GROUP BY "
                                     "decision", (pair,)).fetchall()) if "bridge_approvals" in tables else {}
    except sqlite3.DatabaseError:  # not a store holomem or Hermes wrote
        return None
    finally:
        con.close()
    return {"meta": meta, "rules": rules, "decisions": decisions}


def _store_lines(pair: str, store: dict) -> list[str]:
    side, role = store["side"], store["role"]
    lines = [f"store {store['label']}: {ROLE_NAMES.get((side, role), f'{role} ({side})')} at {store['path']}"]
    plugin = f"holomem {__version__}" if side == "holomem" else "Hermes plugin (version not in the store)"
    endpoint = _endpoint(store)
    if isinstance(endpoint, transport.Ssh):  # not on this computer: its header through a read path (lookup)
        got = default_call(store, {"protocol": PROTOCOL, "op": "lookup", "pair": pair, "store": store["base_id"],
                                   "items": [{"target": 1}]})
        if isinstance(got, transport.TransportFailed) or got.error:
            code = got.code if isinstance(got, transport.TransportFailed) else got.error
            return lines + [f"  over ssh ({endpoint.host}): not reached ({code})"]
        head = got.document
        lines.append(f"  over ssh ({endpoint.host}); base_id {head.get('base_id') or 'none'}; epoch "
                     f"{head.get('epoch', 0)} (journal {store['epoch']}); generation {head.get('generation', 0)}")
        return lines
    found = _meta_ro(Path(store["path"]), pair)
    if found is None:
        made_later = role == "receiver"
        return lines + ["  " + ("not made yet: the first sync makes it" if made_later else "missing: no store there")]
    meta = found["meta"]
    base = meta.get("bridge_store_id")
    bound = "" if not store["base_id"] else (" (bound)" if base == store["base_id"] else
                                             f"; ANOTHER STORE than the bound {store['base_id']}: wrong_store")
    lines.append(f"  {plugin}; schema {meta.get('schema_version', '?')}, history {meta.get('history_schema', 'none')}")
    lines.append(f"  base_id {base or 'none'}{bound}; epoch {meta.get(f'bridge_epoch:{pair}', 0)} (journal "
                 f"{store['epoch']}); generation {meta.get(f'bridge_generation:{pair}', 0)}; role "
                 f"{meta.get(f'bridge_role:{pair}') or '-'}")
    if found["decisions"]:
        lines.append("  decisions: " + ", ".join(f"{k} {n}" for k, n in sorted(found["decisions"].items())))
    for direction, kind, value in found["rules"]:
        lines.append(f"  rule {direction} {kind} {value}")
    return lines


def check(name: str) -> str:
    """The pair as it stands, read-only, text-free (9.3, T-CHK-01)."""
    path = journal_path(name)
    if not path.is_file():
        raise PairError("no_pair")
    with Journal(path, readonly=True) as journal:
        pair, stores, links = journal.pair(), journal.stores(), journal.links()
        cleanups, questions = journal.cleanups(), journal.questions()
    out = [f"pair {name}: generation {pair['generation']}, " + ", ".join(pair["directions"]),
           f"frozen: {pair['frozen_reason']} ({pair['frozen_store']})" if pair["frozen"] else "frozen: no",
           f"move after: {pair.get('move_after_days') if pair.get('move_after_days') is not None else 7} days"]
    for store in stores:
        out += _store_lines(name, store)
    states = Counter(ln["state"] for ln in links)
    out.append("links: " + (", ".join(f"{k} {n}" for k, n in sorted(states.items())) or "none"))
    moving = sum(1 for ln in links if ln["promote"])
    if moving:
        out.append(f"moves under way: {moving}")
    out.append(f"pending forgets: {states.get('forget_pending', 0)}; cleanup pending: {len(cleanups)}")
    kinds = Counter(q["kind"] for q in questions)
    out.append(f"questions: {len(questions)}" + (" (" + ", ".join(f"{k} {n}" for k, n in sorted(kinds.items())) + ")"
                                                 if kinds else ""))
    return "\n".join(out) + "\n"


# -- setup ----------------------------------------------------------------------------------------------------------

LAYOUTS = {"1": "Hermes and Claude Code / Codex on this computer", "2": "Hermes on a server (VPS) reached by ssh, "
                                                                         "Claude Code / Codex on this computer"}
DIRECTIONS = ("both", "from-hermes", "to-hermes")


def _console() -> bool:
    """A person at a terminal: Windows reports NUL as a tty, so its size is asked too (NUL has none)."""
    try:
        return sys.stdin.isatty() and os.get_terminal_size(sys.stdin.fileno()).columns > 0
    except (OSError, ValueError):
        return False


def _ask(prompt: str, default: str | None = None) -> str:
    try:
        answer = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
    except EOFError:  # no one to answer (Windows reports NUL as a console): the flags are the way
        raise PairError("layout_required") from None
    return answer or (default or "")


def _hermes_endpoint(layout: str, python: str, plugin: str, hermes_home: str, db: str, host: str) -> dict:
    """The Hermes launcher of 6.2, by its file path (no working directory to set), profile and store explicit."""
    argv = [python, f"{plugin.rstrip('/')}/bridge_endpoint.py", "endpoint", "--hermes-home", hermes_home, "--db", db]
    return {"local": argv} if layout == "1" else {"ssh": {"host": host, "command": argv}}


def _plan(layout: str, pair: str, direction: str, hermes_home: str, python: str, plugin: str, host: str) -> list[dict]:
    """[{"pair", "config"}]: one pair per direction that moves facts on. A pair with both directions cannot also move
    received facts into the main store (its source and its main store would be one file: same_store), so "both" is
    two pairs, `<pair>-in` and `<pair>-out`."""
    from .. import config

    sep = "/" if layout == "2" else ("\\" if "\\" in hermes_home else "/")
    profile = f"{hermes_home.rstrip('/').rstrip(chr(92))}{sep}memory_store.db"
    received = f"{hermes_home.rstrip('/').rstrip(chr(92))}{sep}holographic-bridge{sep}"
    made = []
    if direction in ("both", "from-hermes"):
        name = f"{pair}-in" if direction == "both" else pair
        made.append({"pair": name, "config": {"directions": ["hermes->holomem"], "move_after_days": 7, "stores": [
            {"label": "hermes", "side": "hermes", "role": "source", "path": profile,
             "endpoint": _hermes_endpoint(layout, python, plugin, hermes_home, profile, host)},
            {"label": "inbox", "side": "holomem", "role": "receiver", "path": str(inbox_path(name))},
            {"label": "main", "side": "holomem", "role": "main", "path": str(config.load().db_path)}]}})
    if direction in ("both", "to-hermes"):
        name = f"{pair}-out" if direction == "both" else pair
        db = f"{received}{name}.db"
        made.append({"pair": name, "config": {"directions": ["holomem->hermes"], "stores": [
            {"label": "global", "side": "holomem", "role": "source", "path": str(config.load().db_path)},
            {"label": "received", "side": "hermes", "role": "receiver", "path": db,
             "endpoint": _hermes_endpoint(layout, python, plugin, hermes_home, db, host)}]}})
    return made


def setup(args) -> str:
    """The commands and configuration for this install, as text. Writes nothing."""
    layout, host = args.layout, args.host or ""
    interactive = layout is None
    if interactive:
        if not _console():
            raise PairError("layout_required")  # non-interactive: --layout 1|2 and the paths as flags
        print("Where does Hermes run?\n  1) " + LAYOUTS["1"] + "\n  2) " + LAYOUTS["2"])
        layout = _ask("1 or 2", "1")
    if layout not in LAYOUTS:
        raise PairError("bad_layout")
    pair = args.pair or (_ask("A name for the pair", "mia") if interactive else "mia")
    hermes_home = args.hermes_home or (_ask("HERMES_HOME of Hermes (its folder" + (" on the server" if layout == "2"
                                                                                   else "") + ")") if interactive
                                       else "") or "<HERMES_HOME>"
    if layout == "2" and not host:
        host = (_ask("The ssh host of the server (an alias from ~/.ssh/config)") if interactive else "") or "<HOST>"
    python = args.hermes_python or (_ask("The Python Hermes runs on (full path)") if interactive else "") or \
        "<HERMES_PYTHON>"
    plugin = args.hermes_plugin_dir or f"{hermes_home.rstrip('/').rstrip(chr(92))}/plugins/holographic"
    direction = args.direction
    if direction not in DIRECTIONS:
        raise PairError("bad_direction")
    from .orchestrator import PAIR_NAME

    if not PAIR_NAME.fullmatch(pair) or len(pair) > 60:
        raise PairError("bad_pair_name")
    made = _plan(layout, pair, direction, hermes_home, python, plugin, host)
    out = [f"Fact bridge, layout {layout}: {LAYOUTS[layout]}.",
           "Nothing has been written; run the steps below yourself. Replace any <…> first.", ""]
    step = 1
    out.append(f"{step}. On the Hermes side: the plugin holographic (hermes-plugin-holographic) with the fact bridge; in "
               f"{hermes_home}/config.yaml under plugins.hermes-memory-store:")
    out.append("   bridge_received:")
    for item in made:
        sends = item["config"]["directions"] == ["hermes->holomem"]
        out += [f"     {item['pair']}:", "       owner_platform: telegram        # where you talk to the agent",
                '       owner_user_id: "<YOUR USER ID>"   # your id there']
        if sends:
            out.append("       send_from: [profile]            # its facts wait for your answer in your DM")
    if layout == "2":
        step += 1
        remote = next(s["endpoint"]["ssh"] for item in made for s in item["config"]["stores"] if s.get("endpoint"))
        argv = transport.Ssh(remote["host"], tuple(remote["command"])).argv()
        out += ["", f"{step}. Check that this computer reaches it without a password prompt (an ssh key). The answer "
                "is one line with the error code bad_request, which is right: the request names the protocol and nothing else, "
                "so the answer also shows both sides speak it:",
                "   echo '" + json.dumps({"protocol": PROTOCOL}, separators=(",", ":")) + "' | " + shlex.join(argv)]
    for item in made:
        step += 1
        out += ["", f"{step}. Save this as {item['pair']}.json and run: holomem bridge pair-add {item['pair']} --config "
                f"{item['pair']}.json", json.dumps(item["config"], ensure_ascii=False, indent=2)]
    step += 1
    names = " / ".join(item["pair"] for item in made)
    out += ["", f"{step}. Then, for {names}: holomem bridge sync <pair> --dry-run (reads only, shows the plan), "
            "holomem bridge sync <pair> (a run; schedule it to repeat), holomem bridge check <pair> (how it stands).",
            "   Which facts go and which arriving ones move into your memory is asked by the nightly dream "
            "(agent-dreaming, its fact bridge question, «мост») or directly: holomem bridge show <pair> "
            "[--purpose move], holomem bridge resolve <pair> <batch> <answer>."]
    if direction == "both":
        out += ["   Two pairs: a fact moved from Hermes into your memory can later be offered to go back; answer no."]
    return "\n".join(out) + "\n"


# -- the newcomer's hint ----------------------------------------------------------------------------------------------

def hint(enabled: bool) -> str | None:
    """The hint once per home, while no pair exists and it is not turned off; the mark is written when it is given."""
    base = home()
    if not enabled or (base / HINT_MARK).exists() or any((base / "bridge").glob("*/journal.db")):
        return None
    try:
        base.mkdir(parents=True, exist_ok=True)
        (base / HINT_MARK).write_text("shown\n", encoding="utf-8")
    except OSError:  # a home it cannot write to: no hint rather than the same line every time
        return None
    return HINT


def main(args) -> int:
    out = sys.stdout.buffer
    try:
        text = check(args.pair) if args.bridge_command == "check" else setup(args)
    except PairError as refused:
        out.write(f"bridge {args.bridge_command}: {refused.code}\n".encode("utf-8"))
        return 2
    except (OSError, sqlite3.Error):
        out.write(f"bridge {args.bridge_command}: store_unavailable\n".encode("utf-8"))
        return 3
    out.write(text.encode("utf-8"))
    return 0
