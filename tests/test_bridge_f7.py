"""Phase F7 of the fact bridge `bridge/1` on holomem (docs/bridge.md 9.3, 14, 15): `holomem bridge check`, `holomem
bridge setup`, and the one-line hint for a newcomer.

Requirements, in the user's words:
- `check` shows how a pair stands — each store's role, versions, identity, epochs against the journal, links by
  state, pending forgets and cleanup, the rules the owner set (their keys) — without one fact text and without
  changing any store, nor making one that does not exist yet (T-CHK-01, T-APR-07);
- `setup` tells a person what to run for their install — Hermes on this computer, or on a server over ssh — and
  writes nothing anywhere (T-CHK-02); what it prints is a configuration `pair-add` takes as it is; it works without
  a keyboard (flags);
- a holomem user hears once that the bridge exists, and can turn that line off.
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from bridge_world import PAIR, TEXT_A, TEXTS, World, assert_absent

pytest.importorskip("numpy")


@pytest.fixture
def home(tmp_path, monkeypatch):
    from test_bridge_f1_store import ROOT

    monkeypatch.setenv("HOLOMEM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    return tmp_path


def cli(*args: str) -> tuple[int, bytes, bytes]:
    done = subprocess.run([sys.executable, "-m", "holomem", "bridge", *args], capture_output=True,
                          stdin=subprocess.DEVNULL, env=os.environ.copy(), timeout=120)
    return done.returncode, done.stdout, done.stderr


def tree(*roots: Path) -> dict:
    """Every file under *roots*, byte for byte; SQLite's -wal / -shm beside a store a reader opened left aside."""
    from holomem.engine.store import MemoryStore

    out = {}
    for root in roots:
        MemoryStore.release_all_under(root)
        for p in sorted(root.rglob("*")):
            if p.is_file() and not p.name.endswith(("-wal", "-shm")):
                out[str(p)] = p.read_bytes()
    return out


# -- check -------------------------------------------------------------------------------------------------------------

def test_t_chk_01_t_apr_07_check_shows_the_pair_reads_only_and_prints_no_text(home):
    from holomem.bridge_store import add_rule
    from holomem.engine.entity_names import entity_key

    w = World(home, main=True)
    w.linked(TEXT_A)
    with w.store("src") as s:
        add_rule(s, PAIR, "hermes->holomem", "exclude_entity", entity_key("Zorblat Station"))
        add_rule(s, PAIR, "hermes->holomem", "exclude_category", "health")
    before = tree(home)
    code, out, err = cli("check", PAIR)
    assert code == 0 and err == b""
    text = out.decode("utf-8")
    assert tree(home) == before, "every store and the journal byte for byte"
    for line in ("store src: source (Hermes)", "store inbox: inbox (holomem)", "store main: main store (holomem)",
                 "links: active 1", "pending forgets: 0; cleanup pending: 0", "frozen: no", "move after: 7 days"):
        assert line in text, line
    assert len(re.findall(r"base_id [0-9a-f]{32} \(bound\); epoch 1 \(journal 1\)", text)) == 3, text
    assert f"rule hermes->holomem exclude_entity {entity_key('Zorblat Station')}" in text  # the key the owner chose
    assert "rule hermes->holomem exclude_category health" in text
    assert "decisions: send 1" in text and "holomem 0." in text
    assert_absent(out, TEXTS)
    assert_absent(json.dumps(w.receipts("inbox")).encode("utf-8"), TEXTS)


def test_t_chk_01_check_makes_no_store_that_is_not_there_yet(home):
    w = World(home)  # never run: the inbox is made by the first sync, not by a look at the pair
    code, out, _ = cli("check", PAIR)
    assert code == 0 and "store inbox: inbox (holomem)" in out.decode("utf-8")
    assert "not made yet" in out.decode("utf-8") and "base_id none" in out.decode("utf-8")
    assert not w.paths["inbox"].exists()


def test_check_without_a_pair(home):
    assert cli("check", "nopair")[:2] == (2, b"bridge check: no_pair\n")


# -- setup ---------------------------------------------------------------------------------------------------------------

def _configs(text: str) -> dict[str, dict]:
    """{pair: configuration} of every "Save this as <pair>.json" block setup printed."""
    found = {}
    for name, block in re.findall(r"Save this as (\S+)\.json.*?\n(\{.*?\n\})", text, re.S):
        found[name] = json.loads(block)
    return found


@pytest.mark.parametrize("layout", ["1", "2"])
def test_t_chk_02_setup_prints_a_configuration_pair_add_takes_and_writes_nothing(home, layout):
    from holomem.bridge.orchestrator import create_pair

    hermes = home / "hermes home"  # a path with a space
    flags = ["--layout", layout, "--pair", "mia", "--hermes-home", str(hermes), "--hermes-python", "/opt/py/python"]
    if layout == "2":
        flags += ["--host", "my-vps"]
    before = tree(home)
    code, out, err = cli("setup", *flags)
    assert code == 0 and err == b""
    assert tree(home) == before, "setup writes nothing"
    text = out.decode("utf-8")
    configs = _configs(text)
    assert sorted(configs) == ["mia-in", "mia-out"], "both ways: two pairs (a pair's source is never its main store)"
    for name, cfg in configs.items():
        paths = [s["path"] for s in cfg["stores"]]
        assert len(set(paths)) == len(paths)
        hermes_store = next(s for s in cfg["stores"] if s["side"] == "hermes")
        found = hermes_store["endpoint"]["local" if layout == "1" else "ssh"]
        argv = found if layout == "1" else found["command"]
        assert argv[0] == "/opt/py/python" and argv[1].endswith("plugins/holographic/bridge_endpoint.py")
        assert argv[2:] == ["endpoint", "--hermes-home", str(hermes), "--db", hermes_store["path"]]
        if layout == "2":
            assert found["host"] == "my-vps"
        create_pair(name, cfg["stores"], cfg["directions"], move_after_days=cfg.get("move_after_days"))
    if layout == "2":
        assert "ssh -o BatchMode=yes -o ConnectTimeout=15 -T my-vps" in text
    assert "send_from: [profile]" in text and "holomem bridge sync" in text


def test_setup_on_a_server_keeps_the_server_paths_and_its_ssh_check_gets_the_answer_it_names(home, tmp_path):
    """Layout 2 run on Windows: the Hermes store lives on a Linux server. Its path is the server's: the pair keeps it
    as given and `check` prints it as given (not as a path of this computer, `C:\\home\\...`). The ssh test line sends
    a request whose answer it names; holomem's endpoint, which speaks the same protocol as the plugin's, gives exactly
    that answer and makes no file."""
    from holomem.bridge.journal import Journal
    from holomem.bridge.orchestrator import create_pair, journal_path

    server = "/home/u/hermes home"
    code, out, _ = cli("setup", "--layout", "2", "--pair", "vps", "--direction", "from-hermes", "--hermes-home", server,
                       "--hermes-python", "/opt/py/python", "--host", "my-vps")
    assert code == 0
    text = out.decode("utf-8")
    cfg = _configs(text)["vps"]
    create_pair("vps", cfg["stores"], cfg["directions"], move_after_days=cfg.get("move_after_days"))
    with Journal(journal_path("vps")) as journal:
        kept = {s["label"]: s["path"] for s in journal.stores()}
    assert kept["hermes"] == f"{server}/memory_store.db", "a server's path is not a path of this computer"
    # the ssh check: the request it sends, and the answer it says is right
    line = next(x for x in text.splitlines() if "ssh -o BatchMode=yes" in x)
    payload = re.match(r"\s*echo '([^']*)' \| ssh ", line).group(1)
    named = re.search(r"error code (\w+)", text).group(1)
    db = tmp_path / "nowhere" / "memory_store.db"
    done = subprocess.run([sys.executable, "-m", "holomem", "bridge", "endpoint", "--db", str(db)], input=payload.encode(),
                          capture_output=True, env=os.environ.copy(), timeout=120)
    assert json.loads(done.stdout)["error"]["code"] == named, "the check names the answer an endpoint gives"
    assert not db.parent.exists(), "the check opens no store"


def test_setup_without_a_keyboard_needs_its_layout(home):
    before = tree(home)
    assert cli("setup")[:2] == (2, b"bridge setup: layout_required\n")
    assert tree(home) == before


# -- the newcomer's hint -----------------------------------------------------------------------------------------------

def _status() -> str:
    from holomem.status import main

    buffer = io.StringIO()
    with redirect_stdout(buffer):
        main()
    return buffer.getvalue()


def test_the_bridge_is_mentioned_once_per_home(home):
    from holomem.bridge.guide import HINT

    assert HINT in _status()
    assert HINT not in _status(), "once"


def test_bridge_hint_false_turns_the_line_off(home):
    from holomem.bridge.guide import HINT

    root = Path(os.environ["HOLOMEM_HOME"])
    root.mkdir(parents=True)
    (root / "config.toml").write_text("bridge_hint = false\n", encoding="utf-8")
    assert HINT not in _status() and HINT not in _status()
    (root / "config.toml").write_text("", encoding="utf-8")
    assert HINT in _status(), "off kept it back; it was never given"


def test_a_person_with_a_pair_is_not_told(home):
    from holomem.bridge.guide import HINT

    World(home)
    assert HINT not in _status()


def test_a_run_with_no_console_at_all_does_what_a_run_in_a_console_does(home):
    """`holomem bridge sync` on a schedule runs through pythonw: Python then has no stdout and no stderr (both None).
    The run must do its work and end with the same code as in a console, not die on its first line of output."""
    script = ("import sys\nsys.stdout = None\nsys.stderr = None\nfrom holomem.__main__ import main\n"
              "raise SystemExit(main(['bridge', 'status', 'nopair']))\n")
    quiet = subprocess.run([sys.executable, "-c", script], capture_output=True, stdin=subprocess.DEVNULL,
                           env=os.environ.copy(), timeout=120)
    console = cli("status", "nopair")
    assert quiet.returncode == console[0], quiet.stderr.decode("utf-8", "replace")[-600:]
