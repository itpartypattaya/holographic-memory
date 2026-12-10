"""The orchestrator's transport of bridge/1 (docs/bridge.md 6.1-6.3, 14; tests T-WIRE-05, T-WIRE-06a-c of 15).

What the person needs: a request with Cyrillic text reaches the other side's endpoint byte for byte and its answer
comes back whole, whatever the console code page of either process and with spaces and Cyrillic in the store path;
one call is one delivery, never a silent second one; an answer of the endpoint is its answer whatever the exit
status and whether it came locally or through ssh; when there is no answer (ssh refuses, time runs out, nothing or
garbage on stdout) the orchestrator gets `transport_failed` and keeps the operations in flight as `sent` (their
outcome is unknown, 9.5); and the fact text is in none of the places 14 forbids: argv, environment, stderr, logs,
the result it reports.

The endpoint and ssh here are stand-ins written into a folder with spaces and Cyrillic in its name: no real ssh, no
real store."""
from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from holomem.bridge import transport

ROOT = Path(__file__).resolve().parents[1]
MESSAGES = ROOT / "tests" / "fixtures" / "bridge" / "messages"
TEXT = "Маркер 7f3a: тестовый роутер в комнате Б."

ENDPOINT = r'''
import json, os, subprocess, sys, time

def arg(name):
    return sys.argv[sys.argv.index(name) + 1]

def answer(document, code=0):
    sys.stdout.buffer.write(json.dumps(document, ensure_ascii=False).encode("utf-8"))
    sys.stdout.buffer.flush()
    sys.exit(code)

folder, mode = os.path.dirname(arg("--db")), arg("--mode")
with open(os.path.join(folder, "calls.log"), "a", encoding="utf-8") as log:
    log.write(mode + "\n")
with open(os.path.join(folder, "argv.json"), "w", encoding="utf-8") as f:
    json.dump(sys.argv[1:], f)
raw = sys.stdin.buffer.read()
with open(os.path.join(folder, "received.bin"), "wb") as f:
    f.write(raw)
text = json.loads(raw.decode("utf-8"))["ops"][1]["revision"]["content"] if mode != "echo" else ""

if mode == "echo":
    try:
        request = json.loads(raw.decode("utf-8"))
    except ValueError:
        answer({"protocol": "bridge/1", "error": {"code": "bad_request"}}, 2)
    answer({"protocol": "bridge/1", "echo": request})
if mode == "reject":
    sys.stderr.write("bridge: bad_request\n")
    answer({"protocol": "bridge/1", "error": {"code": "bad_request"}}, 2)
if mode == "refuse":
    sys.stderr.write("bridge: no_store\n")
    answer({"protocol": "bridge/1", "error": {"code": "no_store"}}, 3)
if mode == "internal":
    # an exception inside apply: the code only on stdout; a careless log line with the text on stderr
    sys.stderr.write("Traceback (most recent call last): ValueError: " + text + "\nbridge: internal_error\n")
    answer({"protocol": "bridge/1", "error": {"code": "internal_error"}}, 3)
if mode == "odd-exit":
    answer({"protocol": "bridge/1", "results": []}, 1)
if mode == "crash":
    # what a careless endpoint may leave behind: the text in a traceback, on both streams
    # bytes, not text: a non-UTF-8 console (cp1252 on CI Windows) would fail the write and leave stdout empty
    sys.stdout.buffer.write(("Traceback: " + text + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
    sys.stderr.write("Traceback (most recent call last): ValueError: " + text + "\n")
    sys.exit(1)
if mode == "garbage":
    sys.stdout.buffer.write(b'{"protocol": "bridge/1", "ops": [')
    sys.exit(0)
if mode == "empty":
    sys.exit(0)
if mode == "error-garbage":
    sys.stdout.buffer.write(b"oops")
    sys.exit(2)
if mode == "not-bridge":
    answer({"protocol": "bridge/2"})
if mode == "bad-error":
    answer({"protocol": "bridge/1", "error": "bad_request"}, 2)
if mode == "error-text":
    answer({"protocol": "bridge/1", "error": {"code": text}}, 2)
if mode == "error-message":
    answer({"protocol": "bridge/1", "error": {"code": "internal_error", "message": text}}, 3)
if mode == "deep":
    sys.stdout.buffer.write(b'{"protocol": "bridge/1", "x": ' + b"[" * 100000)
    sys.exit(0)
if mode == "answer-then-hang":
    # the whole answer is out, then the endpoint hangs (cleanup, a lock): the answer still counts (6.3)
    sys.stdout.buffer.write(b'{"protocol": "bridge/1", "error": {"code": "bad_request"}}')
    sys.stdout.buffer.flush()
    time.sleep(30)
if mode == "no-protocol":
    answer({"error": {"code": "bad_request"}}, 2)
if mode == "big":
    sys.stdout.buffer.write(b'{"protocol": "bridge/1", "pad": "' + b"x" * (8 * 1024 * 1024) + b'"}')
    sys.exit(0)
if mode == "hang":
    time.sleep(30)
if mode == "hang-child":
    # like `uv run`: the launcher waits for a child of its own that holds the same stdout
    # the child leaves a trace if it outlives the call
    survivor = os.path.join(folder, "survived.txt")
    code = "import sys, time; time.sleep(4); open(sys.argv[1], 'w').write('survived')"
    subprocess.Popen([sys.executable, "-c", code, survivor], stdin=subprocess.DEVNULL).wait()
sys.exit(1)
'''

FAKE_SSH = r'''
import json, os, shlex, subprocess, sys, time

folder, mode = os.environ["FAKE_SSH_DIR"], os.environ["FAKE_SSH_MODE"]
with open(os.path.join(folder, "ssh-argv.json"), "w", encoding="utf-8") as f:
    json.dump(sys.argv[1:], f)
with open(os.path.join(folder, "ssh-env.json"), "w", encoding="utf-8") as f:
    json.dump(dict(os.environ), f)
if mode == "refuse":
    sys.stderr.write("anton@hr-ovh: Permission denied (publickey).\n")
    sys.exit(255)
if mode == "hang":
    time.sleep(30)
    sys.exit(255)
if mode == "drop":
    # the connection breaks after the remote endpoint has answered in full: ssh's own exit status, the answer kept
    subprocess.run(shlex.split(sys.argv[-1]))
    sys.exit(255)
# the remote login shell runs the one command string it was given
sys.exit(subprocess.run(shlex.split(sys.argv[-1])).returncode)
'''

# the orchestrator in a process of its own whose locale and console are not UTF-8
DRIVER = r'''
import json, locale, sys
sys.path.insert(0, sys.argv[1])
from holomem.bridge import transport

spec = json.loads(open(sys.argv[2], "rb").read().decode("utf-8"))
result = transport.call(transport.Local(tuple(spec["argv"])), spec["request"], timeout=60)
out = {"locale": locale.getpreferredencoding(False), "stdout": sys.stdout.encoding, "type": type(result).__name__,
       "exit_code": getattr(result, "exit_code", None), "document": getattr(result, "document", None),
       "reason": getattr(result, "reason", None)}
open(sys.argv[3], "wb").write(json.dumps(out).encode("ascii"))
'''


def _request() -> dict:
    request = json.loads((MESSAGES / "apply-request.json").read_bytes().decode("utf-8"))
    assert request["ops"][1]["kind"] == "add"
    request["ops"][1]["revision"]["content"] = TEXT
    return request


def _texts(node) -> list[str]:
    """Every fact text a request carries (the `content` of its revisions)."""
    if isinstance(node, dict):
        return [v for k, v in node.items() if k == "content" and isinstance(v, str)] + [
            t for v in node.values() for t in _texts(v)]
    if isinstance(node, list):
        return [t for v in node for t in _texts(v)]
    return []


TEXTS = _texts(_request())


def assert_no_text(where: str, blob) -> None:
    """No fact text of the request in *blob*: as a string, or as bytes in UTF-8 or a console code page."""
    assert TEXTS and TEXT in TEXTS
    for text in TEXTS:
        if isinstance(blob, str):
            assert text not in blob, where
            assert json.dumps(text)[1:-1] not in blob, where  # nor \u-escaped
        else:
            for encoding in ("utf-8", "cp866", "cp1251"):
                assert text.encode(encoding, errors="ignore") not in bytes(blob), (where, encoding)
            assert json.dumps(text)[1:-1].encode("ascii") not in bytes(blob), (where, "\\u-escaped")


@pytest.fixture
def place(tmp_path):
    """A folder like a real one on Windows: spaces and Cyrillic in the name; the endpoint and the fake ssh in it."""
    folder = tmp_path / "Память агента" / "моя база"
    folder.mkdir(parents=True)
    (folder / "fake endpoint.py").write_text(ENDPOINT, encoding="utf-8")
    (folder / "fake ssh.py").write_text(FAKE_SSH, encoding="utf-8")
    return folder


def _endpoint_argv(place: Path, mode: str) -> tuple[str, ...]:
    return (sys.executable, str(place / "fake endpoint.py"), "endpoint", "--db", str(place / "memory store.db"),
            "--mode", mode)


def _ssh(place: Path, monkeypatch, mode: str, endpoint_mode: str = "echo") -> transport.Ssh:
    monkeypatch.setenv("FAKE_SSH_DIR", str(place))
    monkeypatch.setenv("FAKE_SSH_MODE", mode)
    return transport.Ssh(host="mia", remote_argv=_endpoint_argv(place, endpoint_mode),
                         ssh=(sys.executable, str(place / "fake ssh.py")))


def _calls(place: Path) -> list[str]:
    log = place / "calls.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _assert_failed_quietly(result, reason: str, caplog, capfdbinary) -> None:
    """`transport_failed` for *reason*, the operations in flight left `sent`, and no text in the result or in what
    the orchestrator printed or logged."""
    assert isinstance(result, transport.TransportFailed), result
    assert (result.code, result.reason, result.intents) == ("transport_failed", reason, "sent")
    assert_no_text("result", repr(result) + str(result) + repr(vars(result)))
    out, err = capfdbinary.readouterr()
    assert_no_text("stdout", out)
    assert_no_text("stderr", err)
    assert_no_text("log", "\n".join(r.getMessage() for r in caplog.records))


# T-WIRE-05


def test_cyrillic_round_trips_whatever_the_code_page(place, tmp_path):
    """The orchestrator runs without UTF-8 mode and with a cp866 console (on Windows its locale is then the ANSI code
    page, cp1251 or cp1252), the endpoint with a cp866 console: the request arrives as UTF-8 bytes without a BOM, the
    answer comes back whole, the store path with spaces and Cyrillic arrives as one argument, and once."""
    request = _request()
    spec = tmp_path / "spec.json"
    spec.write_bytes(json.dumps({"argv": _endpoint_argv(place, "echo"), "request": request}).encode("ascii"))
    (place / "driver.py").write_text(DRIVER, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUTF8"}
    env.update(PYTHONUTF8="0", PYTHONIOENCODING="cp866")
    out = tmp_path / "out.json"
    done = subprocess.run([sys.executable, "-X", "utf8=0", str(place / "driver.py"), str(ROOT), str(spec), str(out)],
                          stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=120)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    result = json.loads(out.read_bytes())
    # the conditions are real: the console is cp866 and, on Windows, the locale is not UTF-8 (a Linux locale is left
    # as it is: one that is not UTF-8 there cannot even hold the Cyrillic path of the endpoint)
    assert result["stdout"] == "cp866"
    if os.name == "nt":
        assert result["locale"].lower().replace("-", "") != "utf8", "Windows set to UTF-8 as its ANSI code page"

    assert (result["type"], result["exit_code"]) == ("Answer", 0), result
    assert result["document"]["echo"] == request
    received = (place / "received.bin").read_bytes()
    assert not received.startswith(b"\xef\xbb\xbf")
    assert json.loads(received.decode("utf-8")) == request
    argv = json.loads((place / "argv.json").read_text(encoding="utf-8"))
    assert argv[argv.index("--db") + 1] == str(place / "memory store.db")
    assert _calls(place) == ["echo"]


def test_ssh_gets_the_fixed_command_as_one_quoted_string(place, monkeypatch):
    """Through ssh the remote shell splits the command: a path with spaces and Cyrillic must arrive whole; ssh gets
    exactly the options of 6.3; the text travels only in the pipe, not in ssh's argv or environment."""
    endpoint = _ssh(place, monkeypatch, "ok")
    request = _request()
    result = transport.call(endpoint, request, timeout=60)

    assert isinstance(result, transport.Answer), result
    assert (result.exit_code, result.document["echo"]) == (0, request)
    ssh_argv = json.loads((place / "ssh-argv.json").read_text(encoding="utf-8"))
    assert ssh_argv[:-1] == ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-T", "mia"]
    assert shlex.split(ssh_argv[-1]) == list(endpoint.remote_argv)
    argv = json.loads((place / "argv.json").read_text(encoding="utf-8"))
    assert argv[argv.index("--db") + 1] == str(place / "memory store.db")
    assert_no_text("ssh argv", json.dumps(ssh_argv, ensure_ascii=False))
    assert_no_text("ssh environment", (place / "ssh-env.json").read_text(encoding="utf-8"))
    assert _calls(place) == ["echo"]


@pytest.mark.parametrize(("mode", "exit_code", "error"), [("reject", 2, "bad_request"), ("refuse", 3, "no_store"),
                                                         ("odd-exit", 1, None)])
def test_an_answer_is_an_answer_whatever_the_exit_status(place, mode, exit_code, error):
    """Exit 2 or 3 with an error answer is the endpoint refusing (nothing written there), not a lost answer: the
    orchestrator must not treat it as `sent`. A complete answer with any other status is still the answer (6.3)."""
    result = transport.call(transport.Local(_endpoint_argv(place, mode)), _request(), timeout=60)
    assert isinstance(result, transport.Answer), result
    assert (result.exit_code, result.error) == (exit_code, error)
    assert _calls(place) == [mode]


def test_the_document_is_kept_out_of_the_answers_repr(place):
    """An answer holds fact text (an export, an echo); printing or logging the answer object must not show it."""
    result = transport.call(transport.Local(_endpoint_argv(place, "echo")), _request(), timeout=60)
    assert isinstance(result, transport.Answer) and result.document["echo"]["ops"][1]["revision"]["content"] == TEXT
    assert_no_text("repr", repr(result) + str(result))


# T-WIRE-06


@pytest.mark.parametrize("mode", ["reject", "refuse", "internal", "odd-exit"])
def test_06a_through_ssh_an_answer_is_handled_as_locally(place, monkeypatch, mode, caplog, capfdbinary):
    """(a) The remote endpoint answers with exit 2 or 3: the same `Answer` as from the same endpoint run locally.
    (c) An exception inside apply is `internal_error`, and the text the endpoint wrote to its stderr reaches neither
    the orchestrator's output, nor its log, nor the result."""
    caplog.set_level(logging.DEBUG)
    result = transport.call(_ssh(place, monkeypatch, "ok", mode), _request(), timeout=60)
    local = transport.call(transport.Local(_endpoint_argv(place, mode)), _request(), timeout=60)
    assert isinstance(result, transport.Answer) and vars(result) == vars(local)
    assert_no_text("result", repr(result) + str(result))
    out, err = capfdbinary.readouterr()
    assert_no_text("stdout", out)
    assert_no_text("stderr", err)
    assert_no_text("log", "\n".join(r.getMessage() for r in caplog.records))
    if mode == "internal":
        assert result.error == "internal_error"
    assert _calls(place) == [mode, mode]


def test_06a_an_answer_survives_ssh_dropping_after_it(place, monkeypatch):
    """ssh exits 255 after the remote endpoint wrote its whole answer: stdout is read first, the answer counts."""
    result = transport.call(_ssh(place, monkeypatch, "drop"), _request(), timeout=60)
    assert isinstance(result, transport.Answer), result
    assert (result.exit_code, result.document["echo"]) == (255, _request())


def test_ssh_refused_is_transport_failed(place, monkeypatch, caplog, capfdbinary):
    """(b) ssh exits 255 with nothing on stdout (key refused, e.g. the agent lost it after sleep):
    `transport_failed`, operations stay `sent`, the endpoint never ran, ssh's own message is not passed on, no text
    anywhere."""
    caplog.set_level(logging.DEBUG)
    result = transport.call(_ssh(place, monkeypatch, "refuse"), _request(), timeout=60)
    _assert_failed_quietly(result, "ssh_failed", caplog, capfdbinary)
    assert "Permission denied" not in repr(result)
    assert _calls(place) == []
    assert_no_text("ssh argv", (place / "ssh-argv.json").read_text(encoding="utf-8"))
    assert_no_text("ssh environment", (place / "ssh-env.json").read_text(encoding="utf-8"))


def test_ssh_timeout_is_transport_failed(place, monkeypatch, caplog, capfdbinary):
    """(b) ssh hangs: the call returns at its timeout with `transport_failed`, operations `sent`, no text."""
    caplog.set_level(logging.DEBUG)
    started = time.monotonic()
    result = transport.call(_ssh(place, monkeypatch, "hang"), _request(), timeout=1)
    assert time.monotonic() - started < 12
    _assert_failed_quietly(result, "timeout", caplog, capfdbinary)


def test_endpoint_crash_leaves_no_text_behind(place, monkeypatch, caplog, capfdbinary):
    """The remote endpoint dies with the text in a traceback on stdout and stderr: `transport_failed`, and neither
    stream reaches the orchestrator's output, log or result."""
    caplog.set_level(logging.DEBUG)
    result = transport.call(_ssh(place, monkeypatch, "ok", "crash"), _request(), timeout=60)
    _assert_failed_quietly(result, "bad_answer", caplog, capfdbinary)
    assert _calls(place) == ["crash"]


def test_timeout_kills_the_launchers_child_too(place, caplog, capfdbinary):
    """A launcher like `uv run` waits for a child that holds the same pipe: at the timeout the whole tree goes (a
    surviving child could go on writing to the store or hold its lock into the next run), the call returns, and the
    request was delivered once, not retried."""
    caplog.set_level(logging.DEBUG)
    started = time.monotonic()
    result = transport.call(transport.Local(_endpoint_argv(place, "hang-child")), _request(), timeout=2)
    assert time.monotonic() - started < 12
    _assert_failed_quietly(result, "timeout", caplog, capfdbinary)
    assert _calls(place) == ["hang-child"]
    time.sleep(6)
    assert not (place / "survived.txt").exists(), "the launcher's child outlived the call"


@pytest.mark.parametrize(("mode", "reason"), [("empty", "no_answer"), ("garbage", "bad_answer"),
                                              ("error-garbage", "bad_answer"), ("no-protocol", "bad_answer"),
                                              ("crash", "bad_answer")])
def test_06b_through_ssh_no_answer_is_transport_failed(place, monkeypatch, mode, reason, caplog, capfdbinary):
    """(b) The remote endpoint prints nothing, garbage, a document without `protocol`, or dies with the text in a
    traceback: `transport_failed`, operations `sent`, as locally, with no text anywhere."""
    caplog.set_level(logging.DEBUG)
    result = transport.call(_ssh(place, monkeypatch, "ok", mode), _request(), timeout=60)
    local = transport.call(transport.Local(_endpoint_argv(place, mode)), _request(), timeout=60)
    assert type(result) is type(local) and vars(result) == vars(local)
    _assert_failed_quietly(result, reason, caplog, capfdbinary)
    assert _calls(place) == [mode, mode]


@pytest.mark.parametrize(("mode", "reason"), [("garbage", "bad_answer"), ("empty", "no_answer"),
                                              ("error-garbage", "bad_answer"), ("no-protocol", "bad_answer"),
                                              ("not-bridge", "bad_answer"), ("bad-error", "bad_answer"),
                                              ("error-text", "bad_answer"), ("error-message", "bad_answer"),
                                              ("deep", "bad_answer"), ("big", "too_large")])
def test_a_broken_answer_is_transport_failed(place, mode, reason, caplog, capfdbinary):
    """No complete bridge/1 object on stdout (nothing, a truncated document, no or a foreign protocol, an error
    without a code or not in the form of 6.1 — free text as its code, a message beside it: answers are codes, never
    text —, nesting too deep to parse, more than 8 MiB), whatever the exit status: no answer, so the outcome is unknown (`sent`), not success."""
    result = transport.call(transport.Local(_endpoint_argv(place, mode)), _request(), timeout=60)
    _assert_failed_quietly(result, reason, caplog, capfdbinary)
    assert _calls(place) == [mode]


def test_a_launcher_that_does_not_exist_is_transport_failed(place, caplog, capfdbinary):
    result = transport.call(transport.Local((str(place / "нет такого.exe"), "endpoint")), _request(), timeout=60)
    _assert_failed_quietly(result, "launch_failed", caplog, capfdbinary)


def test_an_answer_complete_before_the_timeout_counts(place):
    """The endpoint wrote its whole answer and then hung: at the timeout the tree goes, and the answer it gave is
    still its answer (6.3: stdout first), not a lost one that would leave the operations `sent`."""
    started = time.monotonic()
    result = transport.call(transport.Local(_endpoint_argv(place, "answer-then-hang")), _request(), timeout=2)
    assert time.monotonic() - started < 12
    assert isinstance(result, transport.Answer), result
    assert result.error == "bad_request"
    assert _calls(place) == ["answer-then-hang"]


def test_a_lone_surrogate_is_refused_without_the_text(place):
    """A request that cannot be UTF-8 (a lone surrogate in a text) is the orchestrator's error: refused before
    anything starts, and the exception carries no part of the request (UnicodeEncodeError would hold all of it)."""
    request = _request()
    request["ops"][1]["revision"]["content"] = TEXT + "\ud800"
    with pytest.raises(ValueError) as refused:
        transport.call(transport.Local(_endpoint_argv(place, "echo")), request, timeout=60)
    error = refused.value
    assert type(error) is ValueError
    assert error.__cause__ is None and error.__context__ is None
    assert_no_text("exception", repr(error) + str(error) + repr(error.args))
    assert _calls(place) == []


def test_a_request_over_the_limit_is_not_sent(place):
    """6.1: at most 8 MiB. A bigger request is the orchestrator's error: refused before anything starts."""
    request = _request()
    request["ops"][1]["revision"]["content"] = "я" * (transport.MAX_BYTES // 2 + 1)
    with pytest.raises(ValueError) as refused:
        transport.call(transport.Local(_endpoint_argv(place, "echo")), request, timeout=60)
    assert "я" not in str(refused.value)
    assert _calls(place) == []


@pytest.mark.skipif(os.name != "nt", reason="console windows are a Windows matter")
def test_a_sync_run_without_a_console_starts_its_endpoint_without_a_window(tmp_path):
    """`holomem bridge sync` runs on a schedule through pythonw (no console). Each endpoint it starts — ssh, or a local
    launcher — is a console program: started plainly it gets a console window of its own, flashed on the person's
    screen at every run. The endpoint here reports whether it has a console window; the run gets its answer and the
    endpoint has none."""
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.is_file():
        pytest.skip("no pythonw.exe beside this interpreter")
    endpoint = tmp_path / "endpoint.py"
    endpoint.write_text("import ctypes, json, sys\nsys.stdin.buffer.read()\n"
                        "print(json.dumps({'protocol': 'bridge/1', 'window': bool(ctypes.windll.kernel32.GetConsoleWindow())}))\n",
                        encoding="utf-8")
    runner = tmp_path / "runner.py"
    runner.write_text("import json, sys\nsys.path.insert(0, sys.argv[1])\nfrom holomem.bridge import transport\n"
                      "got = transport.call(transport.Local((sys.argv[2], sys.argv[3])), {'protocol': 'bridge/1'}, timeout=60)\n"
                      "open(sys.argv[4], 'w').write(json.dumps(got.document if isinstance(got, transport.Answer) else str(got)))\n",
                      encoding="utf-8")
    out = tmp_path / "out.json"
    root = str(Path(__file__).resolve().parent.parent)
    subprocess.run([str(pythonw), str(runner), root, sys.executable, str(endpoint), str(out)], timeout=120, check=True)
    assert json.loads(out.read_text(encoding="utf-8")) == {"protocol": "bridge/1", "window": False}
