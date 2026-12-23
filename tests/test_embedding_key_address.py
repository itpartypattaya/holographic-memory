"""The OpenAI key goes to OpenAI only, unless the person names it for another address.

Requirements:
- a config.toml that sets only embedding_url sends no key it was not told to send: OPENAI_API_KEY, in the environment
  or in $HOLOMEM_HOME/.env, is taken by itself only for https://api.openai.com (its default port, or 443 written out);
- a local server needs nothing more: it is asked without a key;
- any other https address needs embedding_key_env, and holomem says so by that name, never showing a value;
- a variable the person did name is sent where they said, a local http server too, OPENAI_API_KEY included;
- as the Claude Code plugin the key is the plugin's option, given for the address in embedding_url: it needs no name;
- an address with a user name or a password in it is refused and never shown; a query (a deployment) stays allowed.
"""
from __future__ import annotations

import subprocess
import sys

import pytest

from _launch import LAUNCH, child_env
from holomem import config as holo_config
from holomem.engine import embeddings
from holomem.memory import Context, open_memory
from test_hooks import context, seed
from test_meaning import FILLER, ROOT, TARGET, Endpoint, vectors
from test_plugin_embedding_key import OPTION_KEY, _hook

FAKE = "fake-openai-key-0001"


@pytest.fixture
def endpoint():
    ep = Endpoint()
    yield ep
    ep.close()


@pytest.fixture
def home(tmp_path):
    return tmp_path / "holo"


def toml(url: str, name: str | None = None) -> str:
    return (f'embeddings = true\nembedding_url = "{url}"\nembedding_model = "bge-m3"\n'
            + (f'embedding_key_env = "{name}"\n' if name is not None else ""))


def run(home, *args) -> subprocess.CompletedProcess:
    env = child_env(HOLOMEM_HOME=str(home), OPENAI_API_KEY=FAKE, PYTHONIOENCODING="utf-8")
    return subprocess.run([sys.executable, "-I", "-c", LAUNCH, str(ROOT), *args], capture_output=True, env=env,
                          timeout=120)


@pytest.fixture
def opened(home, monkeypatch):
    """The endpoint as holomem opens it from a config.toml, OPENAI_API_KEY set in the environment."""
    memories = []

    def open_with(text: str, plugin: bool = False):
        home.mkdir(exist_ok=True)
        (home / "config.toml").write_text(text, encoding="utf-8")
        monkeypatch.setenv("HOLOMEM_HOME", str(home))
        monkeypatch.setenv("OPENAI_API_KEY", FAKE)
        cfg = holo_config.load()
        assert cfg.usable, cfg.problems
        memories.append(open_memory(cfg, Context(client="claude-code", plugin=plugin)))
        return memories[-1].embedder

    yield open_with
    for memory in memories:
        memory.close()


# -- a local server ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", [None, ""])
def test_only_an_address_sends_no_openai_key_to_it(home, endpoint, name):
    seed(home, [(text, []) for text in FILLER], toml(endpoint.url, name))
    (home / ".env").write_text(f"OPENAI_API_KEY={FAKE}\n", encoding="utf-8")
    done = run(home, "embed")
    assert done.returncode == 0, done.stdout.decode(errors="replace")
    assert vectors(home) == len(FILLER)  # the local server was asked, and works with no key
    assert endpoint.requests and set(endpoint.auth) == {None}


def test_a_key_named_for_a_local_server_is_sent_to_it(home, endpoint):
    seed(home, [(text, []) for text in FILLER], toml(endpoint.url, "OPENAI_API_KEY"))
    assert run(home, "embed").returncode == 0
    assert set(endpoint.auth) == {f"Bearer {FAKE}"}


# -- which address the OpenAI key belongs to --------------------------------------------------------------------------

@pytest.mark.parametrize("url", ["https://api.openai.com/v1", "https://api.openai.com:443/v1", "https://API.OpenAI.com/v1",
                                 "https://api.openai.com"])
def test_openai_itself_needs_no_name(opened, url):
    embedder = opened(toml(url))
    assert embedder._key() == FAKE and embedder.unavailable() == ""


def test_with_no_address_it_is_openai(opened):
    assert opened("embeddings = true\n")._key() == FAKE


OTHERS = ["https://embeddings.example.com/v1", "https://api.openai.com:8443/v1", "https://api.openai.com.example.net/v1",
          "https://notapi.openai.com/v1", "https://example.com/api.openai.com/v1", "https://example.com/v1?host=api.openai.com"]


@pytest.mark.parametrize("url", OTHERS)
def test_another_address_needs_a_name(opened, url):
    embedder = opened(toml(url))
    assert embedder._key() == ""
    why = embedder.unavailable()
    assert "embedding_key_env" in why and FAKE not in why
    assert embedder.embed(["the office plant"]) is None and embedder.calls == 0  # nothing left the machine


def test_another_address_gets_the_key_named_for_it(opened, monkeypatch):
    monkeypatch.setenv("HOLO_TEST_OTHER_KEY", "fake-other-key-0002")
    embedder = opened(toml(OTHERS[0], "HOLO_TEST_OTHER_KEY"))
    assert embedder._key() == "fake-other-key-0002" and embedder.unavailable() == ""


def test_status_says_what_to_set(home):
    seed(home, [(TARGET, [])], toml(OTHERS[0]))
    said = run(home, "status").stdout.decode("utf-8")
    line = next(x for x in said.splitlines() if x.startswith("search by meaning:"))
    assert "embedding_key_env" in line and "OPENAI_API_KEY: in the environment" not in line and FAKE not in said


# -- the plugin -------------------------------------------------------------------------------------------------------

def test_the_plugins_option_is_the_key_of_any_address(home, endpoint, opened, monkeypatch):
    seed(home, [(text, []) for text in FILLER + [TARGET]], toml(endpoint.url))
    assert run(home, "embed").returncode == 0
    endpoint.auth.clear()
    context(_hook(home, plugin=True, option=OPTION_KEY))
    assert endpoint.auth and set(endpoint.auth) == {f"Bearer {OPTION_KEY}"}
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_EMBEDDING_API_KEY", OPTION_KEY)
    embedder = opened(toml(OTHERS[0]), plugin=True)
    assert embedder._key() == OPTION_KEY and embedder.unavailable() == ""


@pytest.mark.parametrize("key", ["hf_" + "aBcDeFgHiJ" * 3 + "aBcD", "npm_" + "aBcDeFgHiJ" * 3 + "123456"])
def test_a_key_pasted_where_its_name_goes_is_not_shown(home, opened, key):
    assert key not in opened(toml(OTHERS[0], key)).unavailable()
    assert key.encode() not in run(home, "status").stdout


# -- a login in the address -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("url", ["https://someone:hunter2pw@embeddings.example.com/v1", "https://someone@embeddings.example.com/v1",
                                 "http://someone:hunter2pw@127.0.0.1:8080/v1", "https://:hunter2pw@api.openai.com/v1"])
def test_an_address_with_a_login_is_refused_and_not_shown(home, opened, url):
    embedder = opened(toml(url, "OPENAI_API_KEY"))
    why = embedder.unavailable()
    assert "embedding_url" in why and "password" in why
    assert embedder.embed(["the office plant"]) is None and embedder.calls == 0
    said = run(home, "status")
    assert b"someone" not in said.stdout + said.stderr and b"hunter2pw" not in said.stdout + said.stderr


def test_a_query_in_the_address_stays(opened):
    embedder = opened(toml("https://embeddings.example.com/v1?deployment=d1&mail=a@b.example", "OPENAI_API_KEY"))
    assert embedder.unavailable() == ""
    assert embedder._url == "https://embeddings.example.com/v1/embeddings?deployment=d1&mail=a@b.example"


def test_an_unreadable_port_is_refused_not_a_crash():
    embedder = embeddings.Embedder(embeddings.Settings({"embedding_url": "https://api.openai.com:abc/v1"}),
                                   values={"OPENAI_API_KEY": FAKE})
    assert embedder.unavailable() and embedder._key() == ""
