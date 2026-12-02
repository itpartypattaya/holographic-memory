"""A merge does not drop a detail only a copy says (0.12.0; the same guard as hermes-plugin-holographic 0.34.0).

Requirements, in the user's words:
- `memory_merge` keeps the text of the fact that stays; a copy leaves the present. So when a copy says a number, a
  date, a version, a host, a path or an address the fact that stays does not say, or one of the two says "not" and the
  other does not, the merge would silently drop what is true now. Such a merge is refused whole: nothing is written,
  and the answer names the copy and what it would lose, and what to do instead (correct the fact that stays, change or
  end the fact that no longer holds, or merge anyway with accept_loss: true).
- An honest merge is not refused: a retelling in other words, a fact that stays saying more than the copy, a number
  inside a longer one of the fact that stays ("9" in "9:00"), the same number written otherwise, hyphenated words and
  abbreviations without digits, the same negation on both sides, a number only in the copy's keywords.
- "Merge, I know" (accept_loss: true, the boolean itself) merges and the answer lists what left the present, so the
  agent can tell the person.
- The earlier refusals keep their order and meaning: a version the caller did not see (`expect`), a scheduled job
  merging what it did not store, the same merge again (nothing to do).

The guard lives in the engine (MemoryStore.merge_facts, checked inside the merge's transaction); the refusal text and
`accept_loss` of the tool in holomem's layer, tested through holomem's server in this process."""

from __future__ import annotations

import json

import pytest

pytest.importorskip("numpy")

from holomem.engine.history import ChangedSince, HistoryMixin, NotOwned
from holomem.engine.store import MemoryStore

DIM = 256
SETTINGS = f"hrr_dim = {DIM}\n"


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(HistoryMixin, "_now", staticmethod(lambda: "2026-12-02 12:00:00"))
    monkeypatch.setattr(HistoryMixin, "_today", lambda self: "2026-12-02")


def _snapshot(store) -> dict:
    """Everything a refused merge must leave as it was."""
    tables = ("facts", "fact_versions", "fact_entities", "entities", "fact_confirmations", "fact_merges", "meta",
              "fact_embeddings", "memory_banks", "entity_aliases", "forgotten")
    return {t: [tuple(r) for r in store.read(f"SELECT * FROM {t}")] for t in tables}


# === the engine: MemoryStore.merge_facts =============================================================================


@pytest.fixture
def store(tmp_path, clock):
    s = MemoryStore(str(tmp_path / "memory_store.db"), hrr_dim=DIM)
    yield s
    s.close()


def _add(store, text: str, *, session: str = "s1", keywords=()) -> int:
    tags = "keywords: " + ", ".join(keywords) if keywords else ""
    fact_id, created = store.add_fact_status(text, tags=tags, trust=store.start_trust("said"),
                                             source={"via": "tool", "platform": "claude-code", "session_id": session,
                                                     "user_id": "", "origin": "said"})
    assert created, text
    return fact_id


def _lost(store, keep_text: str, copy_text: str) -> list[dict]:
    """The losses a merge of *copy_text* into *keep_text* is refused with; the store as it was before."""
    from holomem.engine.history import DetailsLost  # imported here: on a store without the guard each case fails alone

    keep, copy = _add(store, keep_text), _add(store, copy_text)
    before = _snapshot(store)
    with pytest.raises(DetailsLost) as refused:
        store.merge_facts(keep, [copy])
    assert _snapshot(store) == before
    assert [loss["fact_id"] for loss in refused.value.losses] == [copy]
    return refused.value.losses


@pytest.mark.parametrize("keep_text, copy_text, lost", [
    ("День рождения Андрея в мае", "Андрей родился 9 мая", "9"),  # a date
    ("Бэкапы сайта лежат на сервере в подвале", "Бэкапы сайта лежат на сервере pve-01", "pve-01"),  # a host
    ("Плагин zorblat обновлён на ноутбуке", "Плагин zorblat обновлён до 0.33.4", "0.33.4"),  # a version
    ("На сервере стоит quxxle 0.33.4", "На сервере стоит quxxle 0.33.0", "0.33.0"),  # another version
    ("У Ани есть рабочая почта", "Рабочая почта Ани — anya@mail.example", "anya@mail.example"),  # no digits
    ("Доза витамина 5.1 мг", "Доза витамина 1.5 мг", "1.5"),  # the same digits in another order
    ("Рост Лены 1.5 метра", "Рост Лены 1.05 метра", "1.05"),  # a zero inside a number is part of it
    ("На сервере стоит quxxle 0.33.4", "На сервере стоит quxxle 0.4.33", "0.4.33"),
    ("Сдача проекта 03.04.2026", "Сдача проекта 04.03.2026", "04.03.2026"),  # day and month swapped
    ("Отчёт по продажам открывается по ссылке",
     "Отчёт по продажам открывается по ссылке https://example.com/report?period=week&view=full",
     "https://example.com/report?period=week&view=full"),  # a URL with its query
])
def test_a_detail_only_the_copy_says_stops_the_merge(store, keep_text, copy_text, lost):
    assert lost in _lost(store, keep_text, copy_text)[0]["details"]


@pytest.mark.parametrize("keep_text, copy_text", [
    ("Маша любит острое", "Маша не любит острое"),
    ("Маша не любит острое", "Маша любит острое"),
    ("Соня рисует фломастерами", "Соня рисует фломастерами, но не карандашами"),
    ("Кофе Антон пьёт с сахаром", "Кофе Антон пьёт без сахара"),
    ("Маше можно орехи", "Маше нельзя орехи"),
    ("Dan eats meat", "Dan doesn't eat meat"),
    ("我吃辣", "我不吃辣"),
    ("ผมกินเผ็ด", "ผมไม่กินเผ็ด"),
])
def test_a_negation_on_one_side_only_stops_the_merge(store, keep_text, copy_text):
    assert _lost(store, keep_text, copy_text)[0]["negation"] is True


def test_one_copy_with_a_detail_stops_the_whole_merge(store):
    from holomem.engine.history import DetailsLost

    keep = _add(store, "Лена ходит в бассейн по субботам")
    plain = _add(store, "По субботам Лена плавает в бассейне")
    detailed = _add(store, "Лена ходит в бассейн по субботам в 10:30")
    before = _snapshot(store)
    with pytest.raises(DetailsLost) as refused:
        store.merge_facts(keep, [plain, detailed])
    assert refused.value.losses == [{"fact_id": detailed, "details": ["10:30"], "negation": False}]
    assert _snapshot(store) == before


@pytest.mark.parametrize("keep_text, copy_text", [
    ("Маша ходит на плавание по вторникам", "По вторникам Маша плавает"),  # a retelling
    ("Андрей родился 9 мая", "День рождения Андрея в мае"),  # the fact that stays says more
    ("Созвон с командой каждый день в 9:00", "Созвон с командой каждый день в 9"),  # 9 inside 9:00
    ("Созвон с командой каждый день в 9 утра", "Созвон с командой каждый день в 09:00"),  # the same number written
    ("Рост Лены 1.5 метра", "Рост Лены 1,5 метра"),
    ("Аренда кондо 25000 бат в месяц", "Аренда кондо 25 000 бат в месяц"),
    ("На сервере стоит holographic 0.33.4", "На сервере стоит holographic v0.33.4"),
    ("Сдача проекта 02.12.2026", "Сдача проекта 2026-12-02"),
    ("会议在3点", "3点开会"),  # an unsegmented run: the digit, not the whole run, is the detail
    ("Дома есть беспроводной интернет", "Дома wi-fi, т.е. беспроводной интернет"),  # no digits: not a detail
    ("У Лейлы 3 кошки", "У Лейлы ۳ кошки"),  # the same digit in another script
    ("Маша не ест мясо", "Мясо Маша не ест"),  # the same negation on both sides
])
def test_an_honest_merge_still_goes_through(store, keep_text, copy_text):
    keep, copy = _add(store, keep_text), _add(store, copy_text)
    result = store.merge_facts(keep, [copy])
    assert result["merged"] == [copy] and "dropped" not in result, result


def test_a_number_only_in_the_copys_keywords_is_not_a_detail(store):
    keep = _add(store, "Квартиру в Джомтьене снимаем у Сомчая")
    copy = _add(store, "Квартиру снимаем у Сомчая в Джомтьене", keywords=["аренда", "2026", "кондо"])
    assert store.merge_facts(keep, [copy])["merged"] == [copy]


def test_accept_loss_merges_and_names_what_left_the_present(store):
    keep = _add(store, "День рождения Андрея в мае")
    copy = _add(store, "Андрей родился 9 мая")
    result = store.merge_facts(keep, [copy], accept_loss=True)
    assert result["merged"] == [copy]
    assert result["dropped"] == [{"fact_id": copy, "details": ["9"], "negation": False}]
    assert "Андрей родился 9 мая" in json.dumps(store.history(keep), ensure_ascii=False)  # kept in history


def test_a_version_the_caller_did_not_see_is_still_the_answer(store):
    keep = _add(store, "День рождения Андрея в мае")
    copy = _add(store, "Андрей родился 9 мая")
    seen = {keep: store._current_version(keep)["version_id"] - 1, copy: store._current_version(copy)["version_id"]}
    with pytest.raises(ChangedSince):
        store.merge_facts(keep, [copy], expect=seen)


def test_a_scheduled_job_is_refused_for_what_it_did_not_store_first(store):
    keep = _add(store, "День рождения Андрея в мае", session="main")
    copy = _add(store, "Андрей родился 9 мая", session="main")
    with pytest.raises(NotOwned):
        store.merge_facts(keep, [copy], session_only="cron1")


def test_the_same_merge_again_changes_nothing(store):
    keep = _add(store, "День рождения Андрея в мае")
    copy = _add(store, "Андрей родился 9 мая")
    store.merge_facts(keep, [copy], accept_loss=True)
    again = store.merge_facts(keep, [copy])  # merged already: nothing to refuse, nothing to do
    assert again["merged"] == [] and again["already"] == [copy]


# === holomem's tool: memory_merge ====================================================================================


@pytest.fixture
def memory(tmp_path, clock, holomem_server):
    return holomem_server(tmp_path / "holo", SETTINGS)


def _tool_add(server, content: str) -> int:
    answer, is_error = server.call("memory_add", content=content, origin="said")
    assert not is_error and answer["status"] == "added", answer
    return answer["fact_id"]


def _store(server):
    return server.server.memory.store


def _refused(server, keep: int, copy: int, **extra) -> str:
    before = _snapshot(_store(server))
    answer, is_error = server.call("memory_merge", fact_id=keep, **{"from": [copy]}, **extra)
    assert is_error and "error" in answer, answer
    assert _snapshot(_store(server)) == before
    return answer["error"]


def test_the_refusal_names_the_copy_the_detail_and_the_ways_out(memory):
    keep = _tool_add(memory, "День рождения Андрея в мае")
    copy = _tool_add(memory, "Андрей родился 9 мая")
    error = _refused(memory, keep, copy)
    assert error.startswith("Not merged") and f"#{copy}" in error and "«9»" in error
    assert "memory_correct" in error and "memory_change" in error and "accept_loss: true" in error
    assert "Nothing was changed" in error


def test_the_refusal_names_a_negation(memory):
    keep = _tool_add(memory, "Маша любит острое")
    copy = _tool_add(memory, "Маша не любит острое")
    assert "negation" in _refused(memory, keep, copy)


def test_accept_loss_true_merges_and_tells_what_to_report(memory):
    keep = _tool_add(memory, "День рождения Андрея в мае")
    copy = _tool_add(memory, "Андрей родился 9 мая")
    answer, is_error = memory.call("memory_merge", fact_id=keep, **{"from": [copy]}, accept_loss=True)
    assert not is_error, answer
    assert answer["merged"] == [copy]
    assert answer["dropped"] == [{"fact_id": copy, "details": ["9"], "negation": False}]
    assert "dropped" in answer["hint"] and "Tell the person" in answer["hint"]


@pytest.mark.parametrize("loose", ["true", "yes", 1])
def test_accept_loss_must_be_true_itself(memory, loose):
    keep = _tool_add(memory, "Маша любит острое")
    copy = _tool_add(memory, "Маша не любит острое")
    assert "negation" in _refused(memory, keep, copy, accept_loss=loose)


def test_accept_loss_on_an_honest_merge_drops_nothing(memory):
    keep = _tool_add(memory, "Маша ходит на плавание по вторникам")
    copy = _tool_add(memory, "По вторникам Маша плавает")
    answer, is_error = memory.call("memory_merge", fact_id=keep, **{"from": [copy]}, accept_loss=True)
    assert not is_error and answer["merged"] == [copy] and "dropped" not in answer, answer
    assert "Tell the person" not in answer["hint"]


def test_the_schema_offers_accept_loss_as_a_boolean(memory):
    tools = memory.request("tools/list")["result"]["tools"]
    merge = next(t for t in tools if t["name"] == "memory_merge")
    assert merge["inputSchema"]["properties"]["accept_loss"]["type"] == "boolean"
    assert "accept_loss" not in merge["inputSchema"].get("required", [])
