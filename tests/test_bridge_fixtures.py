"""The fixtures of the bridge protocol (docs/bridge.md, section 16) say what they claim to.

Requirements:
- `schema-holomem.json` is the schema an empty store gets from this release's own migration. A migration that adds
  or changes a table makes this fail until the fixture is taken again (scripts/bridge_schema_snapshot.py): the
  specification is built on that schema, so a change to it must be seen, not drift past.
- What the specification transfers (section 4.1) exists in both plugins' schemas.
- Every `dirty/*` input is refused by a strict reading of section 6.1, each for its own reason, while
  `control-valid.json` — the same request, clean — is accepted.
- The example messages are documents of `bridge/1`, and their `op_id`s follow the formula of section 8.4.
"""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
from pathlib import Path

import pytest

from holomem.engine.store import MemoryStore

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures" / "bridge"


def _snapshot_module():
    spec = importlib.util.spec_from_file_location("bridge_schema_snapshot", ROOT / "scripts" / "bridge_schema_snapshot.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _schema(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def test_holomem_schema_fixture_is_what_the_migration_builds(tmp_path):
    db = tmp_path / "memory_store.db"
    MemoryStore(db, migrate=True).close()
    now = _snapshot_module().snapshot(db)
    fixture = _schema("schema-holomem.json")
    for part in ("tables", "virtual_tables", "indexes", "triggers", "meta", "rows"):
        assert now[part] == fixture[part], f"{part} differs from schema-holomem.json: take the fixture again"


@pytest.mark.parametrize("name", ["schema-holomem.json", "schema-hermes.json"])
def test_transferred_fields_exist_on_both_sides(name):
    tables = _schema(name)["tables"]
    versions = {c["name"] for c in tables["fact_versions"]}
    assert {"fact_id", "version_id", "content", "category", "tags", "valid_from", "valid_to", "valid_to_exact",
            "status", "src_origin", "src_via", "src_platform", "src_session_id"} <= versions
    assert {"fact_id", "content", "category", "tags"} <= {c["name"] for c in tables["facts"]}
    assert {"fact_id", "forgotten_at", "digests"} <= {c["name"] for c in tables["forgotten"]}
    assert {"from_fact_id", "into_fact_id", "into_version_id"} <= {c["name"] for c in tables["fact_merges"]}
    assert {"key", "value"} <= {c["name"] for c in tables["meta"]}
    meta = _schema(name)["meta"]
    assert meta["tombstone_key"] == "<hex32>"  # its shape only: the key of a real store never leaves it
    assert not any(k.startswith("bridge") for k in meta)  # section 3.1: no store identity yet


class Refused(ValueError):
    pass


def _strict(raw: bytes) -> dict:
    """Section 6.1 read literally: UTF-8 without BOM, one JSON object, no repeated key, no NaN, no lone surrogate."""
    if raw.startswith(b"\xef\xbb\xbf"):
        raise Refused("bom")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("utf8") from None

    def pairs(items):
        keys = [k for k, _ in items]
        if len(set(keys)) != len(keys):
            raise Refused("duplicate key")
        return dict(items)

    def constant(value):
        raise Refused(f"constant {value}")

    try:
        data = json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except json.JSONDecodeError:
        raise Refused("json") from None
    if not isinstance(data, dict):
        raise Refused("not an object")
    try:
        json.dumps(data, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        raise Refused("lone surrogate") from None
    if data.get("protocol") != "bridge/1":
        raise Refused("protocol")
    allowed_top = {"protocol", "op", "pair", "generation", "epoch", "dst_base", "ops"}
    allowed_op = {"op_id", "kind", "src", "src_fingerprint", "revision", "expect"}
    if set(data) - allowed_top or any(set(o) - allowed_op for o in data["ops"]):
        raise Refused("unknown field")
    if any(o["kind"] not in {"add", "link", "change", "correct", "end", "resume", "revert", "forget"} for o in data["ops"]):
        raise Refused("unknown op")
    return data


# each malformed input and the one reason it must be refused for
DIRTY = {
    "empty.bin": "json", "whitespace.bin": "json", "truncated.json": "json", "trailing-garbage.json": "json",
    "bad-utf8.bin": "utf8", "utf16.json": "utf8", "bom.json": "bom", "not-object.json": "not an object",
    "wrong-protocol.json": "protocol", "unknown-field.json": "unknown field", "unknown-op.json": "unknown op",
    "duplicate-keys.json": "duplicate key", "nan.json": "constant NaN", "lone-surrogate.json": "lone surrogate",
}


def test_every_dirty_file_is_listed():
    assert sorted(DIRTY) == sorted(p.name for p in (FIX / "dirty").iterdir() if p.name != "control-valid.json")


def test_control_request_is_accepted():
    assert _strict((FIX / "dirty" / "control-valid.json").read_bytes())["ops"][0]["kind"] == "add"


@pytest.mark.parametrize("name", sorted(DIRTY))
def test_dirty_input_is_refused_for_its_own_reason(name):
    with pytest.raises(Refused) as refused:
        _strict((FIX / "dirty" / name).read_bytes())
    assert str(refused.value) == DIRTY[name]


@pytest.mark.parametrize("path", sorted((FIX / "messages").glob("*.json")), ids=lambda p: p.name)
def test_messages_are_bridge_documents(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if path.name != "receipt-row.json":  # a row of the receipts table, not a message
        assert data["protocol"] == "bridge/1"
    assert b"\r" not in path.read_bytes()


def test_message_op_ids_follow_the_formula():
    vectors = json.loads((FIX / "vectors.json").read_text(encoding="utf-8"))
    key = bytes.fromhex(vectors["pair_key_hex"])
    request = json.loads((FIX / "messages" / "apply-request.json").read_text(encoding="utf-8"))
    checked = 0
    for op in request["ops"]:
        if op["kind"] not in ("add", "end"):
            continue
        base, rest = op["src"].split(":")
        fact_id, version_id = (int(x) for x in rest.split("@"))
        exp = op["expect"]
        target = None if exp is None else f"{request['dst_base']}:{exp['fact_id']}@{exp['version_id']}|{exp['fingerprint']}"
        items = ["bridge-op/1", request["generation"], base, request["dst_base"], fact_id, version_id,
                 op["src_fingerprint"], op["kind"], target]
        data = json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        assert op["op_id"] == "op1:" + hmac.new(key, data, hashlib.sha256).hexdigest()
        checked += 1
    assert checked == 2
