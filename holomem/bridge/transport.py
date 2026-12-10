"""How the orchestrator reaches an endpoint of the other side (docs/bridge.md 6.1-6.3, 14).

One call starts the endpoint once, as a local launcher or through ssh with a fixed command, writes the request into
its stdin pipe as UTF-8 bytes and reads its answer from stdout as UTF-8 bytes: the console code page and the locale of
either process play no part. The request is never in argv or the environment; the endpoint's stderr is not read at
all (a crashing endpoint may print the text there), and nothing here prints or logs.

An answer is an answer whatever the exit status (6.3): stdout is read first, and one complete JSON object with
`"protocol": "bridge/1"` is the endpoint's `Answer`, handled the same from a local endpoint and through ssh (exit 2 or
3 with an error answer is the endpoint refusing, not the transport failing). Only the absence of an answer is
`TransportFailed`: the outcome of the operations in flight is unknown, so the journal keeps them `sent`, to be looked
up by their receipts on the next run (9.5). The transport never retries by itself.

Known limits (6.4), accepted for v1: on Windows a process that outlives a launcher which exited first is not killed at
a timeout (`taskkill /T` follows children from a live pid; a Job Object would be needed), and a process that holds the
request pipe without reading it leaves the writing thread blocked until it exits. Either way the call returns no
later than its timeout plus _REAP seconds, with `transport_failed`.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field

MAX_BYTES = 8 * 1024 * 1024  # one document, either way (6.1)
DEFAULT_TIMEOUT = 300.0  # seconds for a whole call: start, request, answer
CONNECT_TIMEOUT = 15  # ssh's own, for the connection (6.3)
SSH_FAILED = 255  # ssh's exit status for its own errors: refused key, unknown host, no connection
_REAP = 5.0  # seconds to wait for a killed process tree to let go of its pipes

_CODE = re.compile(r"[a-z][a-z_]{0,63}")  # a result code of 8.7
_WINDOWS = os.name == "nt"


@dataclass(frozen=True)
class Local:
    """An endpoint on this computer: the launcher and its arguments, e.g. `uv run ... holomem bridge endpoint --db <path>` (6.2), one string per argument, so a path with spaces or Cyrillic needs no quoting."""

    argv: tuple[str, ...]


@dataclass(frozen=True)
class Ssh:
    """An endpoint on another machine: `ssh -o BatchMode=yes -o ConnectTimeout=15 -T <host> <command>` (6.3). The
    remote shell splits the command, so it is *remote_argv* quoted for a POSIX shell, fixed by the pair's
    configuration; *ssh* is the client to run (a test gives a stand-in)."""

    host: str
    remote_argv: tuple[str, ...]
    ssh: tuple[str, ...] = ("ssh",)

    def argv(self) -> list[str]:
        return [*self.ssh, "-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT_TIMEOUT}", "-T", self.host,
                shlex.join(self.remote_argv)]


@dataclass(frozen=True)
class Answer:
    """The endpoint answered: *document* is its bridge/1 object, which may hold fact text (an export), so it is left
    out of the repr; *exit_code* is the endpoint's (6.1: 0 answered, 2 refused as a whole, 3 store not usable or
    internal error), or ssh's when the connection broke after the answer was complete."""

    exit_code: int
    document: dict = field(repr=False)

    @property
    def error(self) -> str | None:
        """The code of a refusal as a whole (`{"error": {"code": ...}}`), else None."""
        return self.document["error"]["code"] if "error" in self.document else None


@dataclass(frozen=True)
class TransportFailed:
    """No answer. *reason*: launch_failed (the launcher or ssh could not start), ssh_failed (ssh exited 255 with no
    answer), timeout, no_answer (nothing on stdout), bad_answer (not one bridge/1 object), too_large (over
    MAX_BYTES)."""

    reason: str
    code: str = "transport_failed"
    intents: str = "sent"  # the journal's state for the operations of this call: outcome unknown (9.5)


def call(endpoint: Local | Ssh, request: dict, *, timeout: float = DEFAULT_TIMEOUT) -> Answer | TransportFailed:
    """Send *request* to *endpoint* once and return its answer or why there is none."""
    try:
        data = json.dumps(request, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")  # 4.2
    except UnicodeEncodeError:  # a lone surrogate; the exception holds the whole request, text and all
        data = None
    if data is None:  # raised here, not inside the except: no chained exception carries the request
        raise ValueError("bridge request is not valid UTF-8 (a lone surrogate)")
    if len(data) > MAX_BYTES:
        raise ValueError(f"bridge request of {len(data)} bytes is over the limit of {MAX_BYTES}")
    argv = endpoint.argv() if isinstance(endpoint, Ssh) else list(endpoint.argv)
    try:
        # Windows: no console window of its own — a scheduled run (pythonw) would flash one at every call
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                **({"creationflags": subprocess.CREATE_NO_WINDOW} if _WINDOWS
                                   else {"start_new_session": True}))
    except OSError:
        return TransportFailed("launch_failed")
    try:
        out, timed_out = _exchange(proc, data, timeout)
    except BaseException:
        _kill_tree(proc)
        raise
    document = None if len(out) > MAX_BYTES else _document(bytes(out))
    if document is not None:  # stdout first: a whole answer counts, even one followed by a hang (6.3)
        return Answer(proc.returncode, document)
    if timed_out:
        return TransportFailed("timeout")
    if len(out) > MAX_BYTES:
        return TransportFailed("too_large")
    if isinstance(endpoint, Ssh) and proc.returncode == SSH_FAILED:
        return TransportFailed("ssh_failed")
    return TransportFailed("bad_answer" if out.strip() else "no_answer")


def _exchange(proc: subprocess.Popen, data: bytes, timeout: float) -> tuple[bytearray, bool]:
    """Write the request and read the answer in threads of their own, so a child that stops reading or a grandchild
    that keeps the pipe open cannot hold the call past *timeout*. Returns what stdout gave and whether the time ran
    out (the tree was killed then)."""
    out = bytearray()

    def write() -> None:
        try:
            proc.stdin.write(data)
        except OSError:
            pass  # the child closed its stdin or died; its exit status says what happened
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def read() -> None:
        while chunk := proc.stdout.read(65536):
            if len(out) <= MAX_BYTES:  # past the limit keep draining, so the child is not blocked on a full pipe
                out.extend(chunk)

    threads = [threading.Thread(target=write, daemon=True), threading.Thread(target=read, daemon=True)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + timeout
    try:
        proc.wait(timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        threads[1].join(_REAP)
        return out, True
    threads[1].join(max(0.0, deadline - time.monotonic()))
    if threads[1].is_alive():  # the endpoint exited but something it started still holds its stdout
        _kill_tree(proc)
        threads[1].join(_REAP)
        return out, True
    return out, False


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill the endpoint and what it started (a launcher such as `uv run` runs Python as its child, which holds the
    same pipes)."""
    if _WINDOWS:
        if proc.poll() is None:  # its pid is still its own: taskkill /T follows the children from it
            taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
            try:
                subprocess.run([taskkill, "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=_REAP,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            except (OSError, subprocess.SubprocessError):
                pass  # no taskkill or it hung: at least the endpoint itself goes below
        proc.kill()
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # its own session (start_new_session): the group outlives it
        except OSError:
            pass
    try:
        proc.wait(_REAP)
    except subprocess.TimeoutExpired:
        pass


def _document(raw: bytes) -> dict | None:
    """The answer as a bridge/1 object, or None: not UTF-8, a BOM, not one JSON object, NaN or Infinity, nesting too
    deep, no `"protocol": "bridge/1"`, or an error answer not exactly `{"protocol", "error": {"code"}}` with a code
    that is a code (answers are codes, never text: section 2, rule 3)."""
    try:
        document = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
    except (ValueError, RecursionError):  # UnicodeDecodeError and JSONDecodeError (a BOM too) are ValueErrors
        return None
    if not isinstance(document, dict) or document.get("protocol") != "bridge/1":
        return None
    if "error" in document:
        error = document["error"]
        if set(document) != {"protocol", "error"} or not isinstance(error, dict) or set(error) != {"code"}:
            return None
        if not (isinstance(error["code"], str) and _CODE.fullmatch(error["code"])):
            return None
    return document


def _no_constant(name: str):
    raise ValueError(name)  # NaN, Infinity: not JSON (6.1)
