"""How the tests start holomem in a process of its own (hooks, the CLI, the MCP server). A process still running after
STALL seconds writes where each of its threads stands to stack-<pid>.txt in the test's own folder for them (STACKS,
set by conftest.py; outside tmp_path, which some tests list): to a file, not stderr, as a full pipe would hang the
process itself. A failed test prints it, so on a CI machine a hook or a command that hangs for seconds shows where it
hung.

The stacks are read by a thread of the process, under the interpreter's lock. faulthandler reads them without it, and a
thread at work moves its frames meanwhile: on Windows a busy process that had only run for STALL seconds died of it with
0xC0000005 (2026-12-18; 18 runs of 18 with a dump every 2 ms). It is kept for a process whose lock is never released, the
one hang the thread cannot report: after HUNG seconds, when nothing is at work any more."""

STALL = 5.0
HUNG = 30.0
STACKS = "HOLOMEM_TEST_STACKS"

LAUNCH = (
    "import faulthandler, os, sys, threading, traceback\n"
    "sys.path.insert(0, sys.argv.pop(1))\n"
    f"_stacks = os.environ.get('{STACKS}')\n"
    "def _where(file):\n"
    "    for ident, frame in sys._current_frames().items():\n"
    "        if ident != threading.get_ident():\n"
    "            file.write('Thread %d:\\n%s\\n' % (ident, ''.join(traceback.format_stack(frame))))\n"
    "    file.flush()\n"
    "if _stacks and os.path.isdir(_stacks):\n"
    "    _stack = open(os.path.join(_stacks, 'stack-%d.txt' % os.getpid()), 'w', encoding='utf-8')\n"
    f"    faulthandler.dump_traceback_later({HUNG}, exit=False, file=_stack)\n"
    f"    _watch = threading.Timer({STALL}, _where, (_stack,))\n"
    "    _watch.daemon = True\n"
    "    _watch.start()\n"
    "from holomem.__main__ import main\n"
    "sys.exit(main())\n"
)


def child_env(*, drop: tuple[str, ...] = (), **values: str) -> dict[str, str]:
    """The environment of a holomem process a test starts: this one's, without *drop*, with *values* set."""
    import os

    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update(values)
    return env
