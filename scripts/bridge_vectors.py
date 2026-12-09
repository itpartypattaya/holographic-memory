"""Test vectors of docs/bridge.md 4.2-4.3 and 8.4: fingerprint, digest and op_id from fixed test keys.

    python scripts/bridge_vectors.py tests/fixtures/bridge/vectors.json

A literal reading of the formulas in the specification, so that both plugins' implementations (phase F1-F2) can be
checked against the same numbers. The keys are test values, used nowhere else.
"""

import hashlib
import hmac
import json
import sys
import unicodedata
from pathlib import Path

TOMBSTONE_KEY = bytes.fromhex("00112233445566778899aabbccddeeff")  # test value
PAIR_KEY = bytes.fromhex("ffeeddccbbaa99887766554433221100" * 2)  # test value, 32 bytes


def normalize(text: str) -> str:  # docs/bridge.md 4.3; the same function in both plugins' history.py
    return " ".join(unicodedata.normalize("NFKC", text or "").casefold().split()).strip(" .!?;,")


def canonical(rev: dict, entity_keys: list[str]) -> bytes:
    words = sorted(rev["keywords"], key=str.casefold)
    items = ["rev/1", rev["content"], rev["category"], rev["tags"], words, sorted(entity_keys), rev["origin"],
             rev["valid_from"], rev["valid_to"], bool(rev["valid_to_exact"]), rev["status"]]
    return json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def fingerprint(rev: dict, entity_keys: list[str]) -> str:
    fp_key = hmac.new(TOMBSTONE_KEY, b"bridge-fingerprint/1", hashlib.sha256).digest()
    return "f1:" + hmac.new(fp_key, canonical(rev, entity_keys), hashlib.sha256).hexdigest()


def digest(text: str) -> str:
    return hmac.new(TOMBSTONE_KEY, normalize(text).encode("utf-8"), hashlib.sha256).hexdigest()


def op_id(items: list) -> str:
    data = json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "op1:" + hmac.new(PAIR_KEY, data, hashlib.sha256).hexdigest()


def main(out: Path) -> None:
    base = {"content": "Marker 7f3a: the test router sits in room B.", "category": "general", "tags": "",
            "keywords": [], "entities": [], "origin": "said", "valid_from": None, "valid_to": None,
            "valid_to_exact": True, "status": "current"}
    revisions = {
        "plain": (base, []),
        "cyrillic_with_names": ({**base, "content": "Маркер 7f3a: тестовый роутер Zeta стоит в комнате Б.",
                                 "keywords": ["роутер", "Room"], "entities": ["Zeta"]}, ["zeta"]),
        "category_changed_in_place": ({**base, "category": "infrastructure"}, []),
        "ended": ({**base, "status": "ended", "valid_to": "2026-12-01", "valid_to_exact": True}, []),
        "keywords_order_irrelevant": ({**base, "keywords": ["Room", "роутер"]}, []),
    }
    src_a, src_b, dst = "a" * 32, "b" * 32, "c" * 32
    fp = fingerprint(base, [])
    data = {
        "made_by": "scripts/bridge_vectors.py",
        "tombstone_key_hex": TOMBSTONE_KEY.hex(),
        "pair_key_hex": PAIR_KEY.hex(),
        "fingerprints": {name: {"revision": rev, "entity_keys": keys,
                                "canonical_utf8": canonical(rev, keys).decode("utf-8"),
                                "fingerprint": fingerprint(rev, keys)}
                         for name, (rev, keys) in revisions.items()},
        "digests": [{"text": t, "normalized": normalize(t), "digest": digest(t)} for t in (
            "Marker 7f3a: the test router sits in room B.",
            "  marker 7F3A:  the test router sits in room b ",  # the same digest: normalised alike
            "Маркер 7f3a: тестовый роутер Zeta стоит в комнате Б.",
        )],
        "op_ids": [
            {"why": "add from source A #12 v12", "items": ["bridge-op/1", 1, src_a, dst, 12, 12, fp, "add", None]},
            {"why": "same #12 v12 from source B: must differ",
             "items": ["bridge-op/1", 1, src_b, dst, 12, 12, fp, "add", None]},
            {"why": "end of the same fact: must differ from its add",
             "items": ["bridge-op/1", 1, src_a, dst, 12, 12, fp, "end", f"{dst}:3@3|f1:" + "0" * 64]},
            {"why": "metadata changed in place, same version id: must differ",
             "items": ["bridge-op/1", 1, src_a, dst, 12, 12, fingerprint({**base, "category": "infrastructure"}, []),
                       "add", None]},
            {"why": "next generation of the pair: must differ",
             "items": ["bridge-op/1", 2, src_a, dst, 12, 12, fp, "add", None]},
            {"why": "begin_run", "items": ["bridge-run/1", 1, src_a, 7]},
        ],
    }
    for entry in data["op_ids"]:
        entry["op_id"] = op_id(entry["items"])
    ids = [e["op_id"] for e in data["op_ids"]]
    assert len(set(ids)) == len(ids), "op_id vectors must all differ"
    assert data["digests"][0]["digest"] == data["digests"][1]["digest"]
    fps = data["fingerprints"]
    assert fps["keywords_order_irrelevant"]["fingerprint"] == fingerprint({**base, "keywords": ["роутер", "Room"]}, [])
    assert len({v["fingerprint"] for k, v in fps.items() if k != "keywords_order_irrelevant"}) == 4
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"{len(ids)} op_ids, {len(fps)} fingerprints, {len(data['digests'])} digests -> {out}")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
