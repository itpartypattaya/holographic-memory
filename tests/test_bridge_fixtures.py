"""The fixtures of the bridge protocol (docs/bridge.md, section 16) say what the specification says.

Requirements:
- `schema-holomem.json` is, whole, the schema an empty store gets from this release's own migration: definitions of
  tables, indexes and triggers included. A migration that changes it makes this fail until the fixture is taken again
  (scripts/bridge_schema_snapshot.py).
- What the specification transfers (section 4.1) exists in both plugins' schemas.
- Every hash in `vectors.json` and in the messages is what the formulas of sections 4.2, 4.3 and 8.5 give: this file
  computes them on its own, from the test keys, and does not import the script that wrote them.
- Every message has exactly the fields section 8.1-8.3 and 7 give its operation, every answer answers its request
  operation by operation, every result is a code of section 8.7, and a receipt row has the columns of section 8.4.
- Each `dirty/*` input is refused with the code section 6.1 gives it, and undoing its one defect gives
  `control-valid.json` back byte for byte, while `control-valid.json` itself is accepted.
"""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import re
import unicodedata
from pathlib import Path

import pytest

from holomem.engine.store import MemoryStore

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures" / "bridge"
SPEC = (ROOT / "docs" / "bridge.md").read_text(encoding="utf-8")
VECTORS = json.loads((FIX / "vectors.json").read_text(encoding="utf-8"))
KEYS = {base: bytes.fromhex(k) for base, k in VECTORS["tombstone_keys_hex"].items()}
PAIR_KEY = bytes.fromhex(VECTORS["pair_key_hex"])


def _msg(name: str) -> dict:
    return json.loads((FIX / "messages" / f"{name}.json").read_text(encoding="utf-8"))


# -- the formulas, written again from the specification ------------------------------------------------------------

def ser(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split()).strip(" .!?;,")


def _fp_key(base: str) -> bytes:
    return hmac.new(KEYS[base], b"bridge-fingerprint/1", hashlib.sha256).digest()


def fingerprint(base: str, rev: dict, entity_keys: list[str]) -> str:
    words = sorted(rev["keywords"], key=lambda w: (w.casefold(), w))
    items = ["rev/1", rev["content"], rev["category"], rev["tags"], words, sorted(entity_keys), rev["origin"],
             rev["valid_from"], rev["valid_to"], rev["valid_to_exact"], rev["status"]]
    return "f1:" + hmac.new(_fp_key(base), ser(items), hashlib.sha256).hexdigest()


def core(base: str, rev: dict) -> str:
    words = sorted(rev["keywords"], key=lambda w: (w.casefold(), w))
    items = ["core/1", rev["content"], rev["category"], rev["tags"], words]
    return "c1:" + hmac.new(_fp_key(base), ser(items), hashlib.sha256).hexdigest()


def digest(base: str, text: str) -> str:
    return hmac.new(KEYS[base], normalize(text).encode("utf-8"), hashlib.sha256).hexdigest()


def op_id(items: list) -> str:
    return "op1:" + hmac.new(PAIR_KEY, ser(items), hashlib.sha256).hexdigest()


# -- schemas -------------------------------------------------------------------------------------------------------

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
    assert set(fixture) >= {"tables", "virtual_tables", "indexes", "triggers", "meta", "rows"}
    for part in ("tables", "virtual_tables", "indexes", "triggers", "meta", "rows"):
        assert now[part] == fixture[part], f"{part} differs from schema-holomem.json: take the fixture again"


def test_snapshot_keeps_definitions_and_hides_only_fts5_shadow_tables(tmp_path):
    db = tmp_path / "memory_store.db"
    MemoryStore(db, migrate=True).close()
    module = _snapshot_module()
    before = module.snapshot(db)
    import sqlite3
    conn = sqlite3.connect(db)
    conn.executescript("DROP TRIGGER facts_ai; CREATE TRIGGER facts_ai AFTER INSERT ON facts BEGIN SELECT 1; END;"
                       "CREATE TABLE facts_fts_audit (x TEXT);")
    conn.close()
    after = module.snapshot(db)
    assert after["triggers"]["facts_ai"] != before["triggers"]["facts_ai"]
    assert "facts_fts_audit" in after["tables"]


@pytest.mark.parametrize("name", ["schema-holomem.json", "schema-hermes.json"])
def test_transferred_fields_exist_on_both_sides(name):
    tables = _schema(name)["tables"]
    cols = {t: {c["name"] for c in body["columns"]} for t, body in tables.items()}
    assert {"fact_id", "version_id", "content", "category", "tags", "valid_from", "valid_to", "valid_to_exact",
            "status", "src_origin", "src_via", "src_platform", "src_session_id"} <= cols["fact_versions"]
    assert {"fact_id", "content", "category", "tags"} <= cols["facts"]
    assert {"fact_id", "forgotten_at", "digests"} <= cols["forgotten"]
    assert {"from_fact_id", "into_fact_id", "into_version_id"} <= cols["fact_merges"]
    assert {"version_id", "name", "name_key", "closed_by"} <= cols["version_names"]
    meta = _schema(name)["meta"]
    assert meta["tombstone_key"] == "<hex32>"  # its shape only: the key of a real store never leaves it
    assert not any(k.startswith("bridge") for k in meta)  # section 3.1: no store identity yet
    assert all(t["sql"] for t in _schema(name)["triggers"].values())


# -- vectors -------------------------------------------------------------------------------------------------------

def test_vector_fingerprints_follow_the_formula():
    cases = VECTORS["fingerprints"]
    for name, case in cases.items():
        assert case["fingerprint"] == fingerprint(case["base"], case["revision"], case["entity_keys"]), name
        assert case["core_fingerprint"] == core(case["base"], case["revision"]), name
        assert case["canonical_utf8"].encode("utf-8") == ser(
            ["rev/1", case["revision"]["content"], case["revision"]["category"], case["revision"]["tags"],
             sorted(case["revision"]["keywords"], key=lambda w: (w.casefold(), w)), sorted(case["entity_keys"]),
             case["revision"]["origin"], case["revision"]["valid_from"], case["revision"]["valid_to"],
             case["revision"]["valid_to_exact"], case["revision"]["status"]]), name
    # the cases that tell readings of section 4.2 apart
    assert cases["keywords_casefold_order"]["fingerprint"] == cases["keywords_given_the_other_way"]["fingerprint"]
    assert '["a","B"]' in cases["keywords_casefold_order"]["canonical_utf8"]
    assert cases["keywords_case_kept"]["fingerprint"] != cases["keywords_case_kept_upper"]["fingerprint"]
    assert cases["plain"]["core_fingerprint"] == cases["ended"]["core_fingerprint"] != cases[
        "category_changed_in_place"]["core_fingerprint"]


def test_vector_digests_and_op_ids_follow_the_formula():
    for case in VECTORS["digests"]:
        assert case["normalized"] == normalize(case["text"])
        assert case["digest"] == digest(case["base"], case["text"])
    assert len({c["digest"] for c in VECTORS["digests"][:3]}) == 1  # both ends trimmed, case and spaces folded
    for case in VECTORS["op_ids"]:
        assert case["bytes_utf8"].encode("utf-8") == ser(case["items"])
        assert case["op_id"] == op_id(case["items"]), case["why"]
    assert len({c["op_id"] for c in VECTORS["op_ids"]}) == len(VECTORS["op_ids"])


# -- messages ------------------------------------------------------------------------------------------------------

REVISION = {"content", "category", "tags", "keywords", "entities", "origin", "valid_from", "valid_to",
            "valid_to_exact", "status"}
EXPECT = {"fact_id", "version_id", "fingerprint", "status"}
SRC = {"op_id", "kind", "src", "src_fingerprint"}
OPS = {  # section 8.3: required fields of each kind (optional ones in OPTIONAL)
    "begin_run": {"op_id", "kind", "expect_epoch", "last_op"},
    "add": SRC | {"revision"},
    "link": SRC | {"revision", "target", "expect"},
    "change": SRC | {"revision", "target", "expect"},
    "correct": SRC | {"revision", "target", "expect"},
    "end": SRC | {"target", "expect", "valid_to", "valid_to_exact"},
    "resume": SRC | {"revision", "target", "expect"},
    "revert": SRC | {"target", "expect", "restore_of"},
    "forget": SRC | {"target", "identity", "expect_group"},
    "promote_add": SRC | {"revision"},
    "promote_bind": SRC | {"target", "expect", "main", "main_op"},
    "promote_clear": SRC | {"target", "expect", "bind_op"},
}
OPTIONAL = {"change": {"restore_of"}, "correct": {"restore_of"}, "resume": {"restore_of"}}
APPLY_HEADER = {"protocol", "op", "pair", "generation", "epoch", "src_side", "dst_base", "ops"}


def _codes_of_the_spec() -> set[str]:
    section = SPEC[SPEC.index("### 8.7 Codes"):SPEC.index("## 9. The orchestrator")]
    return {c for line in section.splitlines() if line.startswith("| `")
            for c in re.findall(r"`([a-z_]+)`", line.split("|")[1])}


def _check_op(op: dict) -> None:
    kind = op["kind"]
    assert set(op) - OPTIONAL.get(kind, set()) == OPS[kind], kind
    if "revision" in op:
        assert set(op["revision"]) == REVISION
    if "expect" in op:
        assert set(op["expect"]) == EXPECT
    if "identity" in op:
        assert set(op["identity"]) == {"version_id", "digest"}


def _expected_target(dst: str, op: dict):
    if op["kind"] in ("add", "promote_add"):
        return None
    if op["kind"] == "forget":
        return f"{dst}:{op['target']}@{op['identity']['version_id']}|{op['identity']['digest']}"
    return f"{dst}:{op['target']}@{op['expect']['version_id']}|{op['expect']['fingerprint']}"


def _check_op_id(request: dict, op: dict) -> None:
    if op["kind"] == "begin_run":
        items = ["bridge-run/1", request["generation"], request["dst_base"], op["expect_epoch"] + 1]
    else:
        base, rest = op["src"].split(":")
        fact_id, version_id = (int(x) for x in rest.split("@"))
        items = ["bridge-op/2", request["generation"], request["epoch"], base, request["dst_base"], fact_id, version_id,
                 op["src_fingerprint"], op["kind"], _expected_target(request["dst_base"], op)]
    assert op["op_id"] == op_id(items), op["kind"]


REQUESTS = {"apply-request": "apply-answer", "promote-add-request": "promote-add-answer",
            "promote-bind-request": "promote-bind-answer", "promote-clear-request": "promote-clear-answer",
            "forget-back-request": None}


@pytest.mark.parametrize("name", sorted(REQUESTS))
def test_apply_requests_have_the_fields_and_op_ids_of_the_spec(name):
    request = _msg(name)
    assert set(request) == APPLY_HEADER and request["op"] == "apply" and request["ops"]
    for op in request["ops"]:
        _check_op(op)
        _check_op_id(request, op)
    if name == "apply-request":  # one operation of every kind a source sends
        assert {op["kind"] for op in request["ops"]} == set(OPS) - {"promote_add", "promote_bind", "promote_clear"}


@pytest.mark.parametrize("name", sorted(n for n, a in REQUESTS.items() if a))
def test_every_answer_answers_its_request(name):
    request, answer = _msg(name), _msg(REQUESTS[name])
    assert answer["base_id"] == request["dst_base"] and answer["epoch"] == request["epoch"]
    assert [r["op_id"] for r in answer["results"]] == [op["op_id"] for op in request["ops"]]
    dst = request["dst_base"]
    for op, result in zip(request["ops"], answer["results"]):
        if op["kind"] in ("add", "change", "correct", "resume", "link", "promote_add") and result["result"] != "repeat":
            rev = op["revision"]
            assert result["target"]["fingerprint"] == fingerprint(dst, rev, [e.casefold() for e in rev["entities"]])
            assert result["target"]["digest"] == digest(dst, rev["content"])


def test_export_answer_hashes_and_text_follow_the_rules():
    request, answer = _msg("export-request"), _msg("export-answer")
    base = request["store"]
    assert answer["base_id"] == base
    linked = {e["fact_id"] for e in request["linked"]}
    for fact in answer["facts"]:
        has_text = "revision" in fact
        assert has_text == (fact["status"] in ("current", "ended")), fact["fact_id"]
        if has_text:
            rev = fact["revision"]
            assert fact["fingerprint"] == fingerprint(base, rev, [e.casefold() for e in rev["entities"]])
            assert fact["core_fingerprint"] == core(base, rev)
            assert fact["digest"] == digest(base, rev["content"])
            assert ("agreed_now" in fact) == (fact["fact_id"] in linked)
        if fact["status"] == "forgotten":
            assert fact["digests"] and set(fact) == {"fact_id", "status", "digests"}
    # an end travels without approval only when the core fingerprint is the agreed one (5.2)
    agreed = {e["fact_id"]: e for e in request["linked"]}
    for fact in answer["facts"]:
        if fact["status"] == "ended" and fact["fact_id"] in agreed:
            assert fact["core_fingerprint"] == agreed[fact["fact_id"]]["agreed_core_fingerprint"]


def test_results_are_codes_of_the_spec_and_refusals_have_their_own_op_ids():
    codes = _codes_of_the_spec()
    for path in (FIX / "messages").glob("*-answer.json"):
        for result in json.loads(path.read_text(encoding="utf-8")).get("results", []):
            assert result["result"] in codes, (path.name, result["result"])
    refusals = _msg("apply-refusals")["results"]
    assert all(r["result"] in codes for r in refusals)
    assert len({r["op_id"] for r in refusals}) == len(refusals)
    assert len({r["result"] for r in refusals}) == len(refusals)
    assert _msg("error")["error"]["code"] in codes


def test_lookup_answers_each_item():
    request, answer = _msg("lookup-request"), _msg("lookup-answer")
    assert len(answer["items"]) == len(request["items"])
    for item, got in zip(request["items"], answer["items"]):
        assert set(item) <= {"op_id", "target", "compare"}
        if "op_id" in item:
            assert got["op_id"] == item["op_id"] and {"receipt", "target_now"} <= set(got)
        else:
            assert got["target"] == item["target"] and "state" in got
            assert ("compare" in got) == ("compare" in item)


def test_the_agreed_snapshot_is_the_whole_receipt():
    """A repeat's `then.target` and a lookup's `receipt.target` are the target as the operation left it: every
    `*_after` column of its receipt (8.4: the agreed state after a lost answer), the digest and the merge group too —
    the digest is what a later tombstone is matched against (12.1). Both plugins answer so (F1)."""
    row = _msg("receipt-row")
    whole = {"fact_id": row["target_fact_id"], "version_id": row["target_version_after"],
             "fingerprint": row["target_fp_after"], "status": row["target_status_after"],
             "digest": row["target_digest_after"], "group": json.loads(row["target_group_after"])}
    lookup = next(i for i in _msg("lookup-answer")["items"] if i.get("op_id") == row["op_id"])
    assert lookup["receipt"]["target"] == whole
    repeats = [r for name in ("apply-answer", "apply-refusals") for r in _msg(name)["results"]
               if r["result"] == "repeat" and r["op_id"] == row["op_id"]]
    assert repeats
    assert all(r["then"]["target"] == whole for r in repeats)


def test_receipt_row_has_the_columns_of_the_spec():
    ddl = SPEC[SPEC.index("CREATE TABLE IF NOT EXISTS bridge_receipts ("):]
    ddl = ddl[:ddl.index(");")]
    columns = [line.split()[0] for line in ddl.splitlines()[1:] if line.strip() and not line.strip().startswith("--")]
    assert list(_msg("receipt-row")) == columns


@pytest.mark.parametrize("path", sorted((FIX / "messages").glob("*.json")), ids=lambda p: p.name)
def test_messages_are_bridge_documents(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if path.name != "receipt-row.json":  # a row of the receipts table, not a message
        assert data["protocol"] == "bridge/1"


@pytest.mark.parametrize("path", sorted(p for p in FIX.rglob("*") if p.is_file()), ids=lambda p: p.name)
def test_fixtures_are_lf_as_checked_out(path):
    """The folder is `-text` (so tests/test_line_endings.py leaves it out): its LF is held here, on the bytes a
    checkout gives, Windows included."""
    assert b"\r" not in path.read_bytes()


# -- dirty inputs --------------------------------------------------------------------------------------------------

class Refused(ValueError):
    pass


def _strict(raw: bytes) -> dict:
    """Section 6.1, steps 1-4, read literally (step 5, types and ranges, is the endpoint's)."""
    if raw.startswith(bytes([0xEF, 0xBB, 0xBF])):
        raise Refused("bad_request")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("bad_request") from None

    def pairs(items):
        keys = [k for k, _ in items]
        if len(set(keys)) != len(keys):
            raise Refused("bad_request")
        return dict(items)

    def constant(_value):
        raise Refused("bad_request")

    try:
        data = json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except json.JSONDecodeError:
        raise Refused("bad_request") from None
    if not isinstance(data, dict):
        raise Refused("bad_request")
    try:
        ser(data)
    except UnicodeEncodeError:
        raise Refused("bad_request") from None
    if data.get("protocol") != "bridge/1":
        raise Refused("protocol_mismatch")
    if set(data) - APPLY_HEADER:
        raise Refused("unknown_field")
    for op in data["ops"]:
        allowed = OPS.get(op.get("kind"), set()) | OPTIONAL.get(op.get("kind"), set()) | {"kind"}
        if set(op) - (allowed if op.get("kind") in OPS else set(op)):
            raise Refused("unknown_field")
        if set(op.get("revision", {})) - REVISION or set(op.get("expect", {})) - EXPECT:
            raise Refused("unknown_field")
    if any(op.get("kind") not in OPS for op in data["ops"]):
        raise Refused("unknown_op")
    return data


CONTROL = (FIX / "dirty" / "control-valid.json").read_bytes()
CONTROL_TEXT = CONTROL.decode("utf-8")
MARKER = "Marker 9e2d: this text must never be echoed."


def _without(raw: bytes, added: str) -> bytes:
    text = raw.decode("utf-8")
    assert text.count(added) == 1
    return text.replace(added, "", 1).encode("utf-8")


# each file: the code it must get, and how its one defect is undone (the result must be the control, byte for byte)
DIRTY = {
    "empty.txt": ("bad_request", lambda raw: CONTROL if raw == b"" else raw),
    "whitespace.txt": ("bad_request", lambda raw: CONTROL if raw and not raw.strip() else raw),
    "truncated.json": ("bad_request", lambda raw: CONTROL if raw and CONTROL.startswith(raw) and raw != CONTROL else raw),
    "trailing-garbage.json": ("bad_request",
                              lambda raw: raw[:len(CONTROL)] if raw.startswith(CONTROL) and len(raw) > len(CONTROL) else raw),
    "bad-utf8": ("bad_request", lambda raw: raw.replace(b"this t" + bytes([0xC3, 0x28]) + b"xt", b"this text", 1)),
    "utf16": ("bad_request",
              lambda raw: raw.decode("utf-16").encode("utf-8") if raw[:2] in (bytes([0xFF, 0xFE]), bytes([0xFE, 0xFF]))
              else raw),
    "bom.json": ("bad_request", lambda raw: raw[3:] if raw.startswith(bytes([0xEF, 0xBB, 0xBF])) else raw),
    "not-object.json": ("bad_request", lambda raw: raw[1:-1] if raw[:1] == b"[" and raw[-1:] == b"]" else raw),
    "duplicate-keys.json": ("bad_request",
                            lambda raw: raw.replace(b'"op": "apply", "op": "apply"', b'"op": "apply"', 1)),
    "nan.json": ("bad_request", lambda raw: raw.replace(b'"epoch": NaN', b'"epoch": 7', 1)),
    "lone-surrogate.json": ("bad_request", lambda raw: _without(raw, " " + chr(92) + "ud800")),
    "wrong-protocol.json": ("protocol_mismatch", lambda raw: raw.replace(b'"bridge/2"', b'"bridge/1"', 1)),
    "unknown-field.json": ("unknown_field", lambda raw: _without(raw, f', "note": "{MARKER}"')),
    "unknown-field-op.json": ("unknown_field", lambda raw: _without(raw, f', "note": "{MARKER}"')),
    "unknown-field-revision.json": ("unknown_field", lambda raw: _without(raw, f', "note": "{MARKER}"')),
    "unknown-field-expect.json": ("unknown_field", lambda raw: _without(raw, f'"note": "{MARKER}", ')),
    "unknown-op.json": ("unknown_op", lambda raw: raw.replace(b'"kind": "rewrite"', b'"kind": "add"', 1)),
}


def test_control_request_is_accepted_and_complete():
    data = _strict(CONTROL)
    assert set(data) == APPLY_HEADER
    for op in data["ops"]:
        _check_op(op)
        _check_op_id(data, op)


# Inputs that are not UTF-8 text are described in dirty-derived.json and built here: the repository root is the
# Claude plugin directory, whose validator takes every file for UTF-8 text (tests/test_plugin_directory_files.py).
DERIVED = json.loads((FIX / "dirty-derived.json").read_text(encoding="utf-8"))


def _dirty_bytes(name: str) -> bytes:
    if name not in DERIVED:
        return (FIX / "dirty" / name).read_bytes()
    spec = DERIVED[name]
    source = (FIX / "dirty" / spec["from"]).read_bytes()
    if set(spec) == {"from", "code", "encode"}:
        return source.decode("utf-8").encode(spec["encode"])
    assert set(spec) == {"from", "code", "replace_utf8", "with_hex"}
    assert source.count(spec["replace_utf8"].encode("utf-8")) == 1
    return source.replace(spec["replace_utf8"].encode("utf-8"), bytes.fromhex(spec["with_hex"]))


def test_every_dirty_file_is_listed():
    stored = {p.name for p in (FIX / "dirty").iterdir() if p.name != "control-valid.json"}
    assert not stored & set(DERIVED)
    assert sorted(DIRTY) == sorted(stored | set(DERIVED))
    assert all(DERIVED[name]["code"] == DIRTY[name][0] for name in DERIVED)


@pytest.mark.parametrize("path", sorted((FIX / "dirty").iterdir()), ids=lambda p: p.name)
def test_stored_dirty_inputs_are_utf8_text(path):
    data = path.read_bytes()
    data.decode("utf-8")
    assert b"\0" not in data


def test_no_fixture_is_named_as_a_binary():
    """The fixtures are copied into hermes-plugin-holographic, whose install scan takes any `.bin` for a binary it
    cannot scan: the verdict turns `caution` and the plugin stops updating itself."""
    assert not [p.name for p in FIX.rglob("*") if p.suffix.lower() in {".bin", ".exe", ".dll", ".so", ".dylib"}]


@pytest.mark.parametrize("name", sorted(DIRTY))
def test_dirty_input_has_its_own_defect_and_code(name):
    raw = _dirty_bytes(name)
    code, undo = DIRTY[name]
    with pytest.raises(Refused) as refused:
        _strict(raw)
    assert str(refused.value) == code
    assert raw != CONTROL and undo(raw) == CONTROL, "undoing this file's one defect must give the control request"


def test_dirty_codes_are_the_table_of_the_spec():
    table = SPEC[SPEC.index("| Step | Defect | Code |"):SPEC.index("`dirty/control-valid.json` is")]
    for name, (code, _) in DIRTY.items():
        row = next(line for line in table.splitlines() if f"`{name}`" in line)
        assert f"`{code}`" in row, name
