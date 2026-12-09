"""A text the person asked to forget does not come back by itself (2026-12-10).

Found while planning the fact exchange with Hermes: `holomem import` re-read the client's own memory notes and stored
again a fact the person had forgotten (the note is still on disk: forget does not touch the client's files), and the
same for a text a fact had changed away from or that was corrected as wrong. memory_add stored a forgotten text
without a word, where the Hermes plugin's add says it was forgotten.

Requirements, in the user's words:
- an import never stores a text the person asked to forget, whatever its case, spacing or closing full stop; the
  summary counts it, and --dry-run does not list it as "would add";
- an import does not bring back a text a fact no longer says: a past version (it changed, it ended) or a text corrected
  as wrong; the summary counts it;
- a run after that adds nothing new (the forgotten text is skipped every time, not once);
- memory_add of a forgotten text is stored (the person may have asked to remember it again: the agent cannot tell, as
  in the Hermes plugin), but the answer says it was forgotten, when, and how to forget it again.
"""
from __future__ import annotations

import io
import sqlite3
from pathlib import Path

import pytest

from holomem import importers
from holomem.engine.store import MemoryStore
from test_mcp_server import Client

FORGOTTEN = "The staging database password rotates every Monday."
CHANGED_FROM = "The bakery site is deployed by a GitHub action."
CORRECTED_FROM = "Lena owns the release checklist."
KEPT = "Default to short answers and lead with the outcome."


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "holo"
    monkeypatch.setenv("HOLOMEM_HOME", str(path))
    return path


def _summary(tmp_path: Path, *bullets: str) -> Path:
    path = tmp_path / "memory_summary.md"
    path.write_text("v1\n\n## General Tips\n\n" + "".join(f"- {b}\n" for b in bullets), encoding="utf-8")
    return path


def _import(path: Path, *, dry_run: bool = False) -> tuple[dict, str]:
    out = io.StringIO()
    counts = importers.import_candidates(importers.codex_candidates(path), "codex", dry_run=dry_run, out=out)
    return counts, out.getvalue()


def _contents(home: Path) -> list[str]:
    conn = sqlite3.connect(home / "memory_store.db")
    try:
        return [r[0] for r in conn.execute("SELECT content FROM facts ORDER BY fact_id")]
    finally:
        conn.close()


def _ids(home: Path) -> dict[str, int]:
    conn = sqlite3.connect(home / "memory_store.db")
    try:
        return {c: i for i, c in conn.execute("SELECT fact_id, content FROM facts")}
    finally:
        conn.close()


def _imported_then(tmp_path: Path, home: Path) -> Path:
    """The notes imported once; then the person forgot one fact, one changed in the world, one was corrected."""
    path = _summary(tmp_path, FORGOTTEN, CHANGED_FROM, CORRECTED_FROM, KEPT)
    counts, _ = _import(path)
    assert counts["added"] == 4, counts
    ids = _ids(home)
    store = MemoryStore(home / "memory_store.db")
    try:
        assert store.forget_fact(ids[FORGOTTEN])["forgotten"]
        store.change_fact(ids[CHANGED_FROM], "The bakery site is deployed by hand from a laptop.")
        store.correct_fact(ids[CORRECTED_FROM], "Mark owns the release checklist.")
    finally:
        store.close()
    return path


def test_an_import_does_not_store_again_what_the_person_forgot(tmp_path, home):
    path = _imported_then(tmp_path, home)
    counts, said = _import(path)
    assert FORGOTTEN not in _contents(home)
    assert counts["added"] == 0 and counts["forgotten"] == 1, counts
    assert "forgotten" in said


def test_case_spacing_and_a_full_stop_do_not_get_a_forgotten_text_past(tmp_path, home):
    _imported_then(tmp_path, home)
    variant = _summary(tmp_path, "the  STAGING database password rotates every monday")
    counts, _ = _import(variant)
    assert counts["added"] == 0 and counts["forgotten"] == 1, counts
    assert not any("password" in c.lower() for c in _contents(home))


def test_an_import_does_not_bring_back_a_past_or_a_corrected_text(tmp_path, home):
    path = _imported_then(tmp_path, home)
    counts, said = _import(path)
    facts = _contents(home)
    assert CHANGED_FROM not in facts and CORRECTED_FROM not in facts
    assert counts["older"] == 2, counts
    assert "older" in said


def test_a_dry_run_does_not_offer_them_either(tmp_path, home):
    path = _imported_then(tmp_path, home)
    counts, said = _import(path, dry_run=True)
    assert "would add" not in said.replace("would add 0", "")
    assert counts["added"] == 0 and counts["forgotten"] == 1 and counts["older"] == 2, counts


def test_every_later_run_skips_them_too(tmp_path, home):
    path = _imported_then(tmp_path, home)
    _import(path)
    before = _contents(home)
    counts, _ = _import(path)
    assert _contents(home) == before
    assert counts["added"] == 0 and counts["forgotten"] == 1, counts


@pytest.fixture
def mcp(tmp_path) -> Client:
    client = Client(tmp_path / "mcp").start()
    yield client
    client.close()


def test_memory_add_of_a_forgotten_text_says_so(mcp):
    first, is_error = mcp.call("memory_add", content=FORGOTTEN, origin="said")
    assert not is_error and first["status"] == "added", first
    gone, is_error = mcp.call("memory_forget", fact_id=first["fact_id"])
    assert not is_error and gone["forgotten"], gone
    again, is_error = mcp.call("memory_add", content=FORGOTTEN, origin="said")
    assert not is_error and again["status"] == "added", again
    assert again["forgotten_before"]["fact_id"] == first["fact_id"], again
    assert again["forgotten_before"]["forgotten_at"], again
    assert "forget" in again["hint"] and f"memory_forget {{fact_id: {again['fact_id']}}}" in again["hint"], again


def test_memory_add_of_a_new_text_says_nothing_about_forgetting(mcp):
    answer, is_error = mcp.call("memory_add", content=KEPT, origin="said")
    assert not is_error and answer["status"] == "added", answer
    assert "forgotten_before" not in answer and "forget" not in answer.get("hint", ""), answer
