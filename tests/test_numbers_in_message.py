"""A number in a message says how many or when, not what the message is about (review of 2026-12-23).

Every number was read as an identifier like pve-01: facts without it were left out before they were weighed, and a fact
that held it came whatever it said. "Update Node on the server" brought the rule "never update Node there"; "… to version
20" brought nothing. The rule asked here: a message with a number brings what the same message without it brings."""
from __future__ import annotations

import pytest

from holomem import config
from holomem.engine.text import is_plain_number
from holomem.memory import Context, Memory
from holomem.recall import recall
from holomem.state import State
from holomem.tools import Tools

FACTS = ("На сервере app-box нельзя обновлять Node v18", "Оплата аренды квартиры 5 числа каждого месяца",
         "Команда планирует переезд в Коимбру весной 2027 года", "Встречи клуба проходят по четвергам в баре у пляжа",
         "Дима любит зелёный чай без сахара", "Реранкер слушает порт 8095", "Сайт магазина переехал на 10.0.0.7",
         "The staging database is backed up on pve-01", "The garage in Riga has 3 rooms",
         "Lena orders coffee beans from the roastery every Friday")


@pytest.fixture
def ask(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLOMEM_HOME", str(tmp_path / "home"))
    memory = Memory(config.load(), tmp_path / "m.db")
    tools = Tools(memory, Context("claude-code", "s", str(tmp_path)))
    for text in FACTS:
        assert not tools.call("memory_add", {"content": text, "origin": "said"})[1]
    turn = iter(range(1000))

    def ask(message):
        block = recall(memory, State(tmp_path / "state.db"), Context("claude-code", f"s{next(turn)}", str(tmp_path)), message)
        return {f for f in FACTS if f in block}
    yield ask
    memory.close()


@pytest.mark.parametrize("plain, numbered, wanted", [
    ("Обнови Node на сервере", "Обнови Node на сервере до версии 20", FACTS[0]),
    ("Обнови Node на сервере", "Обнови Node на сервере до 20.11 к 25.12.2026", FACTS[0]),
    ("Напомни про оплату аренды квартиры", "Напомни про оплату аренды квартиры за 2027 год", FACTS[1]),
    ("Где проходят встречи клуба?", "Где проходят встречи клуба 25 декабря?", FACTS[3]),
    ("Где проходят встречи клуба?", "Где проходят встречи клуба 25-го в 21:00?", FACTS[3]),
    ("Напиши пост про переезд в Коимбру", "Напиши 3 поста про переезд в Коимбру", FACTS[2]),
    ("Order coffee beans from the roastery", "Order 12 bags of coffee beans from the roastery", FACTS[9]),
])
def test_a_number_takes_nothing_away_from_the_recall(ask, plain, numbered, wanted):
    before, after = ask(plain), ask(numbered)
    assert wanted in before and before <= after


@pytest.mark.parametrize("message", ["router", "router 99", "router 3", "router 2027"])
def test_a_one_word_message_is_one_with_a_number_too(tmp_path, monkeypatch, message):
    """"Lena?" is about Lena, and so is "Lena 25": the number does not make it a long message that shares one word."""
    monkeypatch.setenv("HOLOMEM_HOME", str(tmp_path / "home"))
    memory = Memory(config.load(), tmp_path / "m.db")
    tools = Tools(memory, Context("claude-code", "s", str(tmp_path)))
    for text in ("The router has 3 antennas", "The router stands in the hall", "The router was bought by Lena"):
        tools.call("memory_add", {"content": text, "origin": "said"})
    block = recall(memory, State(tmp_path / "state.db"), Context("claude-code", "x", str(tmp_path)), message)
    memory.close()
    assert block.count("The router") == 3


@pytest.mark.parametrize("number", ["3", "2027", "20.11", "21:00", "25.12.2026", "2026-12-25", "25/12/2026", "05.11.26", "25-го",
                                    "50%", "16gb", "1,500"])
def test_what_says_how_many_or_when_is_a_plain_number(number):
    assert is_plain_number(number)


@pytest.mark.parametrize("name", ["0.21.6", "1.2.3", "1.20.10", "3.12.10", "10.0.0.7", "v18", "srv1", "pve-01", "gpt-4o"])
def test_a_version_an_address_or_a_code_is_a_name(name):
    """A message about 1.2.5 is not about 1.2.4."""
    assert not is_plain_number(name)


@pytest.mark.parametrize("message", ["Напиши 3 коротких поста для канала", "Give me 3 ideas for the newsletter",
                                     "Составь список праздников на 2027 с датами"])
def test_a_shared_small_number_or_year_alone_brings_no_fact(ask, message):
    assert ask(message) == set()


@pytest.mark.parametrize("message, wanted", [("Что слушает порт 8095?", FACTS[5]), ("8095", FACTS[5]),
                                             ("Remind me please which service on the laptop now runs at 8095, I forgot", FACTS[5]),
                                             ("Что переехало на 10.0.0.7?", FACTS[6]), ("Is pve-01 alive?", FACTS[7])])
def test_a_port_an_address_or_a_host_still_finds_its_fact(ask, message, wanted):
    assert ask(message) == {wanted}


def test_a_message_naming_a_host_is_still_about_that_host_only(ask):
    assert ask("Is the staging database backed up on pve-02?") == set()
