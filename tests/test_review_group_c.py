"""The small findings of the full review of 2026-12-23 (group C): one odd message must not cost a session its memory tools
or a prompt its facts; settings saved by Notepad; what a forget says about the nightly review's copies."""
from __future__ import annotations

import io
import json

import pytest

from holomem import config, mcp_server
from test_hooks import context, home, hook, prompt, seed  # noqa: F401 - home: the fixture
from test_mcp_server import Client, mcp  # noqa: F401 - mcp: the fixture

FACT = "The billing service deploys to the staging server with systemd"
ASKED = "How does the billing service deploy to staging?"
HALF = "\ud83d"  # half of an emoji: json.dumps sends it as \ud83d, as a client that cut a text in the middle does


@pytest.mark.parametrize("params", [["memory_add"], "memory_add", 7, True])
@pytest.mark.parametrize("method", ["tools/call", "initialize"])
def test_parameters_that_are_no_object_are_an_error_not_the_end(mcp, method, params):  # noqa: F811
    mcp.send({"jsonrpc": "2.0", "id": 90, "method": method, "params": params})
    reply = mcp.read()
    assert (reply["id"], reply["error"]["code"]) == (90, -32602)
    assert mcp.request("ping")["result"] == {}


def test_a_line_nested_too_deep_to_read_does_not_end_the_server(mcp):  # noqa: F811
    mcp.send(b"[" * 100_000 + b"]" * 100_000)
    assert mcp.read()["error"]["code"] == -32700
    assert mcp.request("ping")["result"] == {}


def test_a_request_that_fails_inside_is_answered_and_the_next_ones_work(home, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setenv("HOLOMEM_HOME", str(home))

    def broken(self, name, args):
        raise RuntimeError(f"broke on {args['content']}")

    monkeypatch.setattr(mcp_server.Server, "_call", broken)
    call = {"method": "tools/call", "params": {"name": "memory_add", "arguments": {"content": FACT}}}
    lines = [{"id": 1, **call}, {"id": 2, "method": "ping"}, [{"id": 3, **call}, {"id": 4, "method": "ping"}]]
    out = io.BytesIO()
    assert mcp_server.serve("codex", io.BytesIO(b"\n".join(json.dumps(m).encode() for m in lines)), out) == 0
    first, second, batch = map(json.loads, out.getvalue().splitlines())
    assert (first["id"], first["error"]["code"], second["result"]) == (1, -32603, {})
    assert [(r["id"], "error" in r) for r in batch] == [(3, True), (4, False)]
    assert FACT.encode() not in out.getvalue() and FACT not in caplog.text  # the kind of the failure only
    assert "RuntimeError" in caplog.text


def test_half_an_emoji_in_a_call_does_not_end_the_server(mcp):  # noqa: F811
    answer, error = mcp.call("memory_add", content=FACT, keywords=["x" * 45 + HALF])
    assert not error and answer["keywords_dropped"]  # the answer quotes the keyword back
    answer, error = mcp.call("memory_add", content=f"Vera keeps the spare keys in the blue box {HALF}")
    assert not error
    assert [r["fact_id"] for r in mcp.call("memory_search", query="spare keys blue box")[0]["results"]][0] == answer["fact_id"]


def test_a_whole_emoji_arrives_as_it_was_sent(mcp):  # noqa: F811
    text = "Вера любит кофе ☕ и собак 🐕"
    answer, _ = mcp.call("memory_add", content=text)
    assert mcp.call("memory_history", fact_id=answer["fact_id"])[0]["versions"][0]["content"] == text


@pytest.mark.parametrize("where", ["end", "inside", "low half"])
def test_a_prompt_with_half_an_emoji_gets_its_facts(home, where):  # noqa: F811
    (fid,) = seed(home, [(FACT, [])])
    text = {"end": ASKED + " " + HALF, "inside": "How does" + HALF + " the billing service deploy to staging?",
            "low half": "\ude00 " + ASKED}[where]
    assert f"- #{fid} " in context(hook(home, "user-prompt", prompt(text)))


def test_a_prompt_with_half_an_emoji_gets_its_facts_from_the_warm_server(home):  # noqa: F811
    (fid,) = seed(home, [(FACT, [])])
    client = Client(home).start()
    try:
        result = client.request("tools/call", {"name": "memory_recall", "arguments": {
            "prompt": f"{ASKED} {HALF}", "session_id": "s1", "cwd": ""}})["result"]
        assert f"- #{fid} " in result["content"][0]["text"]
    finally:
        client.close()


def test_settings_saved_by_notepad_are_read(tmp_path):
    path = tmp_path / "config.toml"
    path.write_bytes("# моя память\nprefetch_max_facts = 3\n".encode("utf-8-sig"))
    cfg = config.load(path)
    assert cfg.problems == [] and cfg.prefetch_max_facts == 3
    path.write_bytes("# моя память\nprefetch_max_facts = 3\n".encode("cp1251"))  # another encoding: named, never guessed
    assert "UnicodeDecodeError" in config.load(path).problems[0]


@pytest.mark.parametrize("dreams", [True, False])
def test_a_forget_names_the_nightly_reviews_copies_only_where_there_is_one(home, tmp_path, dreams):  # noqa: F811
    dreaming = tmp_path / "dreaming"
    if dreams:
        (dreaming / "profiles" / "global").mkdir(parents=True)
    client = Client(home, env={"DREAMEM_HOME": str(dreaming)}).start()
    try:
        fid = client.call("memory_add", content=FACT)[0]["fact_id"]
        answer, error = client.call("memory_forget", fact_id=fid)
        assert not error and ("dreamem forget-sweep" in answer["hint"]) is dreams
        assert FACT not in json.dumps(answer)
    finally:
        client.close()
