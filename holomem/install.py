"""holomem install claude-code|codex [--scope user|project] [--dry-run] [--uninstall].

What it writes, and only that:

Claude Code
- hooks UserPromptSubmit and SessionStart in ``~/.claude/settings.json`` (user) or ``<project>/.claude/settings.local.json``
  (project), and the permission rule ``mcp__holographic__*`` so the memory tools run without a prompt each;
- the MCP server through Claude Code's own CLI: ``claude mcp add --scope user|local holographic -- <python> -I -m holomem
  mcp --client claude-code`` (``~/.claude.json`` is written by every running session; the CLI is the safe way in).

Codex CLI
- one marked block at the end of ``~/.codex/config.toml`` (user) or ``<project>/.codex/config.toml``:
  ``[mcp_servers.holographic]`` and ``[[hooks.UserPromptSubmit]]`` / ``[[hooks.SessionStart]]``. Codex runs a hook only
  after it is trusted: open ``/hooks`` in Codex once and trust the two.

Every command names this Python by its full path, ``-I`` (isolated: nothing from the working directory is imported).
A file is backed up next to itself before it is changed, the new content must parse, and ``--dry-run`` shows the diff
and writes nothing. Install again replaces what an earlier install added; ``--uninstall`` removes exactly that.
"""
from __future__ import annotations

import difflib
import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

SERVER = "holographic"
PERMISSION = f"mcp__{SERVER}__*"
MARK_BEGIN = "# >>> holographic-memory (holomem install codex) >>>"
MARK_END = "# <<< holographic-memory <<<"
_HOOK_MARK = "-m holomem hook"
RECALL_TOOL = "memory_recall"  # the MCP server's tool for a UserPromptSubmit hook of type mcp_tool (--recall mcp)
_HOOK_TIMEOUT = 15  # seconds; the hook gives up on its own at hook_deadline_seconds (8)


def python_path() -> str:
    return Path(sys.executable).as_posix()


def command(*args: str) -> str:
    """A command line for a POSIX-style shell (Claude Code runs hooks through Git Bash on Windows): the interpreter
    quoted, forward slashes."""
    return " ".join([f'"{python_path()}"', "-I", "-m", "holomem", *args])


def windows_command(python: str, *args: str) -> str:
    """A command line for PowerShell, which Codex uses for command_windows: a quoted path followed by arguments is a
    ParserError there ("Unexpected token '-I'"), so the path goes bare, or after the call operator when it holds a
    space."""
    head = f'& "{python}"' if " " in python else python
    return " ".join([head, "-I", "-m", "holomem", *args])


# -- Claude Code ---------------------------------------------------------------------------------------------------


def claude_home() -> Path:
    """The folder Claude Code reads its user settings from."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def codex_home() -> Path:
    """The folder Codex reads its config from."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()


def claude_settings_path(scope: str, project: Path) -> Path:
    return claude_home() / "settings.json" if scope == "user" else project / ".claude" / "settings.local.json"


def _ours(hook) -> bool:
    """A hook an install of ours wrote: a holomem command, or the mcp_tool recall (--recall mcp)."""
    if not isinstance(hook, dict):
        return False
    return _HOOK_MARK in str(hook.get("command", "")) or (hook.get("type") == "mcp_tool"
                                                          and hook.get("tool") == RECALL_TOOL)


def _prompt_hook(recall: str) -> dict:
    """The UserPromptSubmit hook: a new process per prompt (command, the default), or a call to the running MCP server
    (mcp: no Python start per prompt; recalls nothing while the server is not connected)."""
    if recall == "mcp":
        return {"type": "mcp_tool", "server": SERVER, "tool": RECALL_TOOL,
                "input": {"prompt": "${prompt}", "session_id": "${session_id}", "cwd": "${cwd}"},
                "timeout": _HOOK_TIMEOUT}
    return {"type": "command", "command": command("hook", "user-prompt", "--client", "claude-code"),
            "timeout": _HOOK_TIMEOUT}


def _without_ours(groups: list) -> list:
    kept = []
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict):
            kept.append(group)
            continue
        hooks = [h for h in group.get("hooks", []) if not _ours(h)]
        if hooks:
            kept.append({**group, "hooks": hooks})
        elif not group.get("hooks"):
            kept.append(group)
    return kept


def claude_settings(settings: dict, *, remove: bool = False, recall: str = "command") -> dict:
    """*settings* with our hooks and permission rule (or without them). SessionStart is always a command hook: Claude
    Code skips mcp_tool hooks at launch, before the session's MCP servers are up."""
    out = json.loads(json.dumps(settings))  # a deep copy
    hooks = out.get("hooks") if isinstance(out.get("hooks"), dict) else {}
    for event, name in (("UserPromptSubmit", "user-prompt"), ("SessionStart", "session-start")):
        groups = _without_ours(hooks.get(event, []))
        if not remove:
            hook = _prompt_hook(recall) if name == "user-prompt" else {
                "type": "command", "command": command("hook", name, "--client", "claude-code"), "timeout": _HOOK_TIMEOUT}
            groups.append({"hooks": [hook]})
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    if hooks:
        out["hooks"] = hooks
    else:
        out.pop("hooks", None)
    permissions = out.get("permissions") if isinstance(out.get("permissions"), dict) else {}
    allow = [rule for rule in permissions.get("allow", []) if rule != PERMISSION]
    if not remove:
        allow.append(PERMISSION)
    if allow:
        permissions["allow"] = allow
    else:
        permissions.pop("allow", None)
    if permissions:
        out["permissions"] = permissions
    else:
        out.pop("permissions", None)
    return out


def installed_for_claude(cwd: str = "") -> bool:
    """Whether this installer's hooks are in the settings Claude Code reads for a session in *cwd*: the user's
    settings.json (in CLAUDE_CONFIG_DIR when set), or .claude/settings.local.json of the project (--scope project) in
    *cwd* or the repository it belongs to. The plugin stands aside then: one recall per message, one set of tools."""
    from .config import project_root

    files = [claude_home() / "settings.json"]
    if cwd:
        files += [folder / ".claude" / "settings.local.json" for folder in dict.fromkeys((Path(cwd),
                                                                                         project_root(Path(cwd))))]
    for path in files:
        try:
            settings = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        hooks = settings.get("hooks") if isinstance(settings, dict) else None
        for groups in hooks.values() if isinstance(hooks, dict) else ():
            for group in groups if isinstance(groups, list) else ():
                listed = group.get("hooks") if isinstance(group, dict) else None
                if isinstance(listed, list) and any(_ours(h) for h in listed):
                    return True
    return False


def claude_mcp_commands(scope: str, cli: str, *, remove: bool = False) -> list[list[str]]:
    cli_scope = "user" if scope == "user" else "local"
    drop = [cli, "mcp", "remove", "--scope", cli_scope, SERVER]
    if remove:
        return [drop]
    return [drop, [cli, "mcp", "add", "--transport", "stdio", "--scope", cli_scope, SERVER, "--",
                   python_path(), "-I", "-m", "holomem", "mcp", "--client", "claude-code"]]


# -- Codex ---------------------------------------------------------------------------------------------------------


def codex_config_path(scope: str, project: Path) -> Path:
    return codex_home() / "config.toml" if scope == "user" else project / ".codex" / "config.toml"


def _toml_str(value: str) -> str:
    return json.dumps(value)  # a TOML basic string is a JSON string for everything we write


def codex_block(approval: str = "auto") -> str:
    lines = [MARK_BEGIN, f"[mcp_servers.{SERVER}]", f"command = {_toml_str(python_path())}",
             "args = " + json.dumps(["-I", "-m", "holomem", "mcp", "--client", "codex"]),
             "startup_timeout_sec = 20", f"default_tools_approval_mode = {_toml_str(approval)}", ""]
    for event, name in (("UserPromptSubmit", "user-prompt"), ("SessionStart", "session-start")):
        cmd = command("hook", name, "--client", "codex")
        win = windows_command(python_path(), "hook", name, "--client", "codex")
        lines += [f"[[hooks.{event}]]", f"[[hooks.{event}.hooks]]", 'type = "command"', f"command = {_toml_str(cmd)}",
                  f"command_windows = {_toml_str(win)}", f"timeout = {_HOOK_TIMEOUT}",
                  'statusMessage = "holographic memory"', ""]
    lines.append(MARK_END)
    return "\n".join(lines) + "\n"


def _foreign(inner: str, *, remove: bool) -> str:
    """What is not ours between the marks. Codex adds its own tables at the end of the file — inside our block, before
    the end mark, which is a comment to it (a project's trust, another MCP server): kept, never removed with the block.
    Ours: the server's table, each hook that runs holomem and the bare ``[[hooks.<Event>]]`` header when no other hook is under it. A table
    under the server's (the approvals the person gave its tools) stays with an update and goes with an uninstall."""
    chunks: list[list[str]] = [[]]
    for line in inner.splitlines():
        if line.lstrip().startswith("["):
            chunks.append([])
        chunks[-1].append(line)

    def header(chunk: list[str]) -> str:
        return "".join(chunk[0].split("#", 1)[0].split()).replace('"', "") if chunk else ""

    server = f"[mcp_servers.{SERVER}"
    ours = [header(c) == server + "]" or (remove and header(c).startswith(server + "."))
            or (header(c).startswith("[[hooks.") and header(c).endswith(".hooks]]")
                and any(_HOOK_MARK in line for line in c[1:])) for c in chunks]
    for i, c in enumerate(chunks):
        name = header(c)
        if not name.startswith("[[hooks.") or name.endswith(".hooks]]") or any(line.strip() for line in c[1:]):
            continue
        group = []  # the hooks of this header: a table of another name ends them
        for j in range(i + 1, len(chunks)):
            if header(chunks[j]) != name[:-2] + ".hooks]]":
                break
            group.append(ours[j])
        ours[i] = bool(group) and all(group)  # one of theirs in the group needs the header
    return "\n".join(line for c, mine in zip(chunks, ours) if not mine for line in c).strip("\n")


def codex_text(current: str, *, remove: bool = False, approval: str = "auto") -> str:
    """*current* with our block (replacing an earlier one) or without it."""
    start = current.find(MARK_BEGIN)
    if start == -1:
        parts = [current]
    else:
        end = current.find(MARK_END, start)
        inner = current[start + len(MARK_BEGIN):end if end != -1 else len(current)]
        parts = [current[:start], current[end + len(MARK_END):] if end != -1 else "", _foreign(inner, remove=remove)]
    kept = [p.strip("\n") for p in parts if p.strip()]
    if start == -1 and remove:
        return current
    return "\n\n".join(kept + ([] if remove else [codex_block(approval)])).rstrip("\n") + "\n" if kept or not remove else ""


# -- writing -------------------------------------------------------------------------------------------------------


def _diff(path: Path, old: str, new: str) -> str:
    return "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), str(path), str(path)))


def _write(path: Path, old: str, new: str, dry_run: bool, out) -> bool:
    diff = _diff(path, old, new)
    if not diff:
        print(f"{path}: no change", file=out)
        return False
    print(diff, file=out)
    if dry_run:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(path, backup)
        print(f"backup: {backup}", file=out)
    path.write_text(new, encoding="utf-8", newline="\n")
    return True


def install_claude(scope: str, project: Path, *, remove: bool, dry_run: bool, cli: str | None, out=sys.stdout,
                   recall: str = "command") -> int:
    path = claude_settings_path(scope, project)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        settings = json.loads(old) if old.strip() else {}
    except ValueError:
        print(f"{path} is not valid JSON; fix it first, nothing was changed", file=out)
        return 1
    if not isinstance(settings, dict):
        print(f"{path} is not a JSON object; nothing was changed", file=out)
        return 1
    new = json.dumps(claude_settings(settings, remove=remove, recall=recall), indent=2, ensure_ascii=False) + "\n"
    if new.strip() == "{}" and not old.strip():
        new = old
    _write(path, old, new, dry_run, out)
    cli = cli or shutil.which("claude")
    commands = claude_mcp_commands(scope, cli or "claude", remove=remove)
    for cmd in commands:
        shown = " ".join(f'"{c}"' if " " in c else c for c in cmd)
        if dry_run or not cli:
            print(("would run: " if cli else "run this yourself (claude CLI not found): ") + shown, file=out)
            continue
        result = subprocess.run(cmd, cwd=str(project), capture_output=True, text=True, timeout=60)
        if result.returncode != 0 and "remove" not in cmd:  # removing what is not there is fine
            print(f"failed ({result.returncode}): {shown}\n{result.stderr.strip()}", file=out)
            return 1
        print(f"ran: {shown}", file=out)
    return 0


def install_codex(scope: str, project: Path, *, remove: bool, dry_run: bool, approval: str = "auto",
                  out=sys.stdout) -> int:
    path = codex_config_path(scope, project)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    new = codex_text(old, remove=remove, approval=approval)
    try:
        tomllib.loads(new)
    except tomllib.TOMLDecodeError as exc:
        print(f"{path}: the result would not parse ({type(exc).__name__}); nothing was changed", file=out)
        return 1
    written = _write(path, old, new, dry_run, out)
    if written and not remove:
        print("Codex runs a hook only once it is trusted: open /hooks in Codex and trust the two holographic hooks.",
              file=out)
    return 0


def main(args) -> int:
    project = Path(args.project).resolve()
    if args.client == "claude-code":
        return install_claude(args.scope, project, remove=args.uninstall, dry_run=args.dry_run,
                              cli=getattr(args, "claude_cli", None), recall=getattr(args, "recall", "command"))
    return install_codex(args.scope, project, remove=args.uninstall, dry_run=args.dry_run,
                         approval=getattr(args, "approval", "auto"))
