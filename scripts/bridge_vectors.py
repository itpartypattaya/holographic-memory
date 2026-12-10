"""Test vectors and example messages of docs/bridge.md, made from fixed test keys by the formulas of sections 4 and 8.

    python scripts/bridge_vectors.py tests/fixtures/bridge

Writes vectors.json (fingerprints, core fingerprints, digests, op_ids), messages/*.json and dirty/*: one consistent scenario in
which every hash is what the specification says it is, so both plugins' implementations (phases F1-F2) can be checked
against the same bytes. The keys are test values, used nowhere else. tests/test_bridge_fixtures.py recomputes every hash
on its own.
"""

import hashlib
import hmac
import json
import sys
import unicodedata
from pathlib import Path

P = "bridge/1"
KEYS = {  # tombstone keys of three test stores (hex of 16 bytes, as the plugins keep them)
    "a" * 32: bytes.fromhex("00112233445566778899aabbccddeeff"),  # source: a Hermes profile store
    "b" * 32: bytes.fromhex("102132435465768798a9bacbdcedfe0f"),  # a second Hermes source store
    "c" * 32: bytes.fromhex("ffeeddccbbaa99887766554433221100"),  # receiver: the holomem inbox
    "d" * 32: bytes.fromhex("0f1e2d3c4b5a69788796a5b4c3d2e1f0"),  # the holomem main store (promote)
}
PAIR_KEY = bytes.fromhex("ffeeddccbbaa99887766554433221100" * 2)  # test value, 32 bytes
SRC, SRC2, DST, MAIN = "a" * 32, "b" * 32, "c" * 32, "d" * 32
GEN = 1


def dumps(value) -> bytes:  # section 4.2: the one serialisation every hash input uses
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def normalize(text: str) -> str:  # section 4.3; the same function in both plugins' history.py
    return " ".join(unicodedata.normalize("NFKC", text or "").casefold().split()).strip(" .!?;,")


def keywords_sorted(words: list[str]) -> list[str]:
    return sorted(words, key=lambda w: (w.casefold(), w))


def fp_key(base: str) -> bytes:
    return hmac.new(KEYS[base], b"bridge-fingerprint/1", hashlib.sha256).digest()


def canonical(rev: dict, entity_keys: list[str]) -> list:
    return ["rev/1", rev["content"], rev["category"], rev["tags"], keywords_sorted(rev["keywords"]),
            sorted(entity_keys), rev["origin"], rev["valid_from"], rev["valid_to"], bool(rev["valid_to_exact"]),
            rev["status"]]


def fingerprint(base: str, rev: dict, entity_keys: list[str] | None = None) -> str:
    keys = [e.casefold() for e in rev["entities"]] if entity_keys is None else entity_keys
    return "f1:" + hmac.new(fp_key(base), dumps(canonical(rev, keys)), hashlib.sha256).hexdigest()


def core(base: str, rev: dict) -> str:
    items = ["core/1", rev["content"], rev["category"], rev["tags"], keywords_sorted(rev["keywords"])]
    return "c1:" + hmac.new(fp_key(base), dumps(items), hashlib.sha256).hexdigest()


def digest(base: str, text: str) -> str:
    return hmac.new(KEYS[base], normalize(text).encode("utf-8"), hashlib.sha256).hexdigest()


def op_id(items: list) -> str:
    return "op1:" + hmac.new(PAIR_KEY, dumps(items), hashlib.sha256).hexdigest()


def write_op(src_base, dst_base, src_fact, src_version, src_fp, kind, expected, epoch=7):
    """*epoch*: the header epoch of the request the operation is sent in (docs/bridge.md 8.5)."""
    return op_id(["bridge-op/2", GEN, epoch, src_base, dst_base, src_fact, src_version, src_fp, kind, expected])


def run_op(base: str, new_epoch: int) -> str:  # the epoch begin_run sets: expect_epoch + 1
    return op_id(["bridge-run/1", GEN, base, new_epoch])


def rev(content, **kw) -> dict:
    out = {"content": content, "category": "general", "tags": "", "keywords": [], "entities": [], "origin": "said",
           "valid_from": None, "valid_to": None, "valid_to_exact": True, "status": "current"}
    out.update(kw)
    return out


def ended(r: dict, day="2026-12-01") -> dict:
    return {**r, "status": "ended", "valid_to": day, "valid_to_exact": True}


def state(base, fact_id, version_id, r) -> dict:
    return {"fact_id": fact_id, "version_id": version_id, "fingerprint": fingerprint(base, r), "status": r["status"]}


def expected_target(base, e) -> str:
    return f"{base}:{e['fact_id']}@{e['version_id']}|{e['fingerprint']}"


def vectors() -> dict:
    base = rev("Marker 7f3a: the test router sits in room B.")
    cases = {
        "plain": (base, []),
        "cyrillic_with_names": (rev("Маркер 7f3a: тестовый роутер Zeta стоит в комнате Б.", keywords=["роутер", "Room"],
                                    entities=["Zeta"]), ["zeta"]),
        "category_changed_in_place": ({**base, "category": "infrastructure"}, []),
        "ended": (ended(base), []),
        # casefold order differs from code-point order here ("B" < "a" by code point); the strings keep their case
        "keywords_casefold_order": ({**base, "keywords": ["a", "B"]}, []),
        "keywords_given_the_other_way": ({**base, "keywords": ["B", "a"]}, []),
        "keywords_case_kept": ({**base, "keywords": ["room"]}, []),
        "keywords_case_kept_upper": ({**base, "keywords": ["Room"]}, []),
    }
    fps = {}
    for name, (r, keys) in cases.items():
        fps[name] = {"base": SRC, "revision": r, "entity_keys": keys, "canonical_utf8": dumps(canonical(r, keys)).decode(),
                     "fingerprint": fingerprint(SRC, r, keys), "core_fingerprint": core(SRC, r)}
    assert fps["keywords_casefold_order"]["fingerprint"] == fps["keywords_given_the_other_way"]["fingerprint"]
    assert fps["keywords_case_kept"]["fingerprint"] != fps["keywords_case_kept_upper"]["fingerprint"]
    assert fps["plain"]["core_fingerprint"] == fps["ended"]["core_fingerprint"]
    assert fps["plain"]["fingerprint"] != fps["ended"]["fingerprint"]
    assert fingerprint(SRC, base) != fingerprint(DST, base)
    texts = ["Marker 7f3a: the test router sits in room B.", "  marker 7F3A:  the test router sits in room b ",
             "...Marker 7f3a: the test router sits in room B!?", "Маркер 7f3a: тестовый роутер Zeta стоит в комнате Б."]
    digests = [{"base": SRC, "text": t, "normalized": normalize(t), "digest": digest(SRC, t)} for t in texts]
    assert len({d["digest"] for d in digests[:3]}) == 1  # normalised alike: both edges trimmed
    p = fps["plain"]["fingerprint"]
    ended_fp = fps["ended"]["fingerprint"]
    end_target = f"{DST}:31@40|{fingerprint(DST, base)}"
    ops = [
        {"why": "add from source A #12 v12", "items": ["bridge-op/2", GEN, 7, SRC, DST, 12, 12, p, "add", None]},
        {"why": "same #12 v12 from source B: must differ",
         "items": ["bridge-op/2", GEN, 7, SRC2, DST, 12, 12, p, "add", None]},
        {"why": "end of the same fact: must differ from its add",
         "items": ["bridge-op/2", GEN, 7, SRC, DST, 12, 12, ended_fp, "end", end_target]},
        {"why": "the same end again in a later run, after an end -> revert on both sides: must differ (T-RCP-08)",
         "items": ["bridge-op/2", GEN, 9, SRC, DST, 12, 12, ended_fp, "end", end_target]},
        {"why": "metadata changed in place, same version id: must differ",
         "items": ["bridge-op/2", GEN, 7, SRC, DST, 12, 12, fps["category_changed_in_place"]["fingerprint"], "add", None]},
        {"why": "next generation of the pair: must differ",
         "items": ["bridge-op/2", 2, 7, SRC, DST, 12, 12, p, "add", None]},
        {"why": "begin_run setting epoch 7 on the receiver", "items": ["bridge-run/1", GEN, DST, 7]},
    ]
    for entry in ops:
        entry["bytes_utf8"] = dumps(entry["items"]).decode()
        entry["op_id"] = op_id(entry["items"])
    assert len({e["op_id"] for e in ops}) == len(ops)
    return {"made_by": "scripts/bridge_vectors.py",
            "serialisation": "json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False), UTF-8",
            "tombstone_keys_hex": {b: k.hex() for b, k in KEYS.items()}, "pair_key_hex": PAIR_KEY.hex(),
            "fingerprints": fps, "digests": digests, "op_ids": ops}


def messages() -> dict:
    """One run of pair p1 (generation 1, run 7): source SRC (Hermes) -> receiver DST (holomem inbox), then a promote
    DST -> MAIN, and a forget made in MAIN carried back to SRC."""
    m = {}
    r12 = rev("Marker 7f3a: the test router sits in room B.")
    r13 = rev("Marker 5d0e: the test printer is on floor 2.")
    r9a, r9b = rev("Marker 2c4b: the test build runs nightly."), rev("Marker 2c4b: the test build runs hourly.")
    r10a, r10b = rev("Marker 8e1f: the test disk is 2 TB."), rev("Marker 8e1f: the test disk is 1 TB.")
    r3 = rev("Marker 6a9d: the test VPN is on.")
    r5 = rev("Marker 3b7c: the test backup is weekly.")
    r11a, r11b = rev("Marker 9f2e: the test port is 8080."), rev("Marker 9f2e: the test port is 8081.")
    r4 = rev("Marker 4b1c: an old test fact that was forgotten.")
    s = lambda r: fingerprint(SRC, r)  # noqa: E731 - local shorthand
    d = lambda r: fingerprint(DST, r)  # noqa: E731

    m["identify-request"] = {"protocol": P, "op": "identify", "pair": "p1"}
    m["identify-answer"] = {"protocol": P, "side": "holomem", "base_id": DST, "epoch": 6, "generation": GEN,
                            "last_op": write_op(SRC, DST, 2, 2, s(rev("Marker 1a1a: an earlier test fact.")), "add",
                                                None, epoch=6)}

    linked = [(13, 13, r13), (9, 11, r9a), (10, 15, r10a), (3, 3, r3), (5, 17, ended(r5)), (11, 19, r11a), (4, 4, r4),
              (20, 20, rev("Marker 0d0d: excluded test fact.")), (21, 22, rev("Marker 0e0e: test fact edited."))]
    m["export-request"] = {"protocol": P, "op": "export", "pair": "p1", "generation": GEN, "store": SRC,
                           "linked": [{"fact_id": f, "agreed_version": v, "agreed_fingerprint": s(r),
                                       "agreed_core_fingerprint": core(SRC, r)} for f, v, r in linked],
                           "candidates": True}

    def sendable(fact_id, version_id, r, **extra):
        return {"fact_id": fact_id, "status": r["status"], "version_id": version_id, "fingerprint": s(r),
                "core_fingerprint": core(SRC, r), "digest": digest(SRC, r["content"]), "revision": r, **extra}

    m["export-answer"] = {"protocol": P, "side": "hermes", "base_id": SRC, "epoch": 7, "generation": GEN,
                          "last_op": run_op(SRC, 7), "facts": [
        sendable(12, 12, r12),
        sendable(13, 13, r13, agreed_now="current", history_since_agreed=[]),
        sendable(9, 14, r9b, agreed_now="changed", history_since_agreed=[{"version_id": 14, "status": "current",
                                                                           "fingerprint": s(r9b)}]),
        sendable(10, 16, r10b, agreed_now="corrected", history_since_agreed=[{"version_id": 16, "status": "current",
                                                                             "fingerprint": s(r10b)}]),
        sendable(3, 3, ended(r3), agreed_now="ended", history_since_agreed=[]),
        sendable(5, 18, r5, agreed_now="ended", history_since_agreed=[{"version_id": 18, "status": "current",
                                                                       "fingerprint": s(r5)}]),
        sendable(11, 19, r11a, agreed_now="current", history_since_agreed=[{"version_id": 23, "status": "corrected",
                                                                            "fingerprint": s(r11b)}]),
        {"fact_id": 4, "status": "forgotten", "digests": [digest(SRC, r4["content"])]},
        {"fact_id": 20, "status": "excluded"},
        {"fact_id": 21, "status": "newer_unapproved", "version_id": 24},
        {"fact_id": 15, "status": "changed_since_approval", "version_id": 16},
        {"fact_id": 25, "status": "merged_into", "into": f"{SRC}:26"},
        {"fact_id": 99, "status": "unknown"}]}

    # receiver states as the link agreed them, and the operations of the run
    t7, t6, t5, t2 = state(DST, 7, 9, r9a), state(DST, 6, 6, r10a), state(DST, 5, 5, ended(r5)), \
        state(DST, 2, 21, r11b)
    t8 = state(DST, 8, 8, r13)
    ops = [
        ("begin_run", {"op_id": run_op(DST, 7), "kind": "begin_run", "expect_epoch": 6,
                       "last_op": m["identify-answer"]["last_op"]}),
        ("add", {"op_id": write_op(SRC, DST, 12, 12, s(r12), "add", None), "kind": "add", "src": f"{SRC}:12@12",
                 "src_fingerprint": s(r12), "revision": r12}),
        ("link", {"op_id": write_op(SRC, DST, 13, 13, s(r13), "link", expected_target(DST, t8)), "kind": "link",
                  "src": f"{SRC}:13@13", "src_fingerprint": s(r13), "revision": r13, "target": 8, "expect": t8}),
        ("change", {"op_id": write_op(SRC, DST, 9, 14, s(r9b), "change", expected_target(DST, t7)), "kind": "change",
                    "src": f"{SRC}:9@14", "src_fingerprint": s(r9b), "revision": r9b, "target": 7, "expect": t7}),
        ("correct", {"op_id": write_op(SRC, DST, 10, 16, s(r10b), "correct", expected_target(DST, t6)),
                     "kind": "correct", "src": f"{SRC}:10@16", "src_fingerprint": s(r10b), "revision": r10b,
                     "target": 6, "expect": t6}),
        ("end", {"op_id": write_op(SRC, DST, 3, 3, s(ended(r3)), "end", expected_target(DST, state(DST, 3, 3, r3))),
                 "kind": "end", "src": f"{SRC}:3@3", "src_fingerprint": s(ended(r3)), "target": 3,
                 "expect": state(DST, 3, 3, r3), "valid_to": "2026-12-01", "valid_to_exact": True}),
        ("resume", {"op_id": write_op(SRC, DST, 5, 18, s(r5), "resume", expected_target(DST, t5)), "kind": "resume",
                    "src": f"{SRC}:5@18", "src_fingerprint": s(r5), "revision": r5, "target": 5, "expect": t5}),
        ("revert", {"op_id": write_op(SRC, DST, 11, 19, s(r11a), "revert", expected_target(DST, t2)), "kind": "revert",
                    "src": f"{SRC}:11@19", "src_fingerprint": s(r11a), "target": 2, "expect": t2, "restore_of": 20}),
        ("forget", {"op_id": write_op(SRC, DST, 4, 4, s(r4), "forget", f"{DST}:9@9|{digest(DST, r4['content'])}"),
                    "kind": "forget", "src": f"{SRC}:4@4", "src_fingerprint": s(r4), "target": 9,
                    "identity": {"version_id": 9, "digest": digest(DST, r4["content"])}, "expect_group": []}),
    ]
    m["apply-request"] = {"protocol": P, "op": "apply", "pair": "p1", "generation": GEN, "epoch": 7,
                          "src_side": "hermes", "dst_base": DST, "ops": [o for _, o in ops]}
    after = {"add": state(DST, 31, 40, r12), "link": t8, "change": state(DST, 7, 41, r9b),
             "correct": state(DST, 6, 42, r10b), "end": state(DST, 3, 3, ended(r3)), "resume": state(DST, 5, 43, r5),
             "revert": state(DST, 2, 20, r11a)}
    # the add's target as its receipt keeps it (every *_after column, 8.4): what a repeat and a lookup by op_id give
    agreed_add = {**after["add"], "digest": digest(DST, r12["content"]), "group": []}
    codes = {"add": "added", "link": "linked", "change": "changed", "correct": "corrected", "end": "ended",
             "resume": "resumed", "revert": "reverted"}
    results = [{"op_id": ops[0][1]["op_id"], "result": "epoch", "epoch": 7, "generation": GEN}]
    for kind, o in ops[1:]:
        if kind == "forget":
            results.append({"op_id": o["op_id"], "result": "forgotten", "target": {"fact_id": 9, "status": "forgotten"},
                            "scrub": "pending", "merged_copies": []})
            continue
        t = after[kind]
        text = (o.get("revision") or {}).get("content") or {"end": r3, "revert": r11a}[kind]["content"]
        results.append({"op_id": o["op_id"], "result": codes[kind], "target": {**t, "digest": digest(DST, text),
                                                                                "group": []}})
    m["apply-answer"] = {"protocol": P, "side": "holomem", "base_id": DST, "epoch": 7, "generation": GEN,
                         "results": results}

    refusals = ["exists", "forgotten_here", "past_version_here", "merged_here", "screened", "changed_since",
                "target_merged", "target_forgotten", "not_same_fact", "not_same_text", "group_changed", "already",
                "wrong_store", "wrong_generation", "epoch_mismatch", "rolled_back", "not_approved"]
    m["apply-refusals"] = {"protocol": P, "side": "holomem", "base_id": DST, "epoch": 7, "generation": GEN, "results": [
        {"op_id": write_op(SRC, DST, 100 + i, 100 + i, s(rev(f"Marker r{i:02d}: refused test fact.")), "add", None),
         "result": code} for i, code in enumerate(refusals)] + [
        {"op_id": ops[1][1]["op_id"], "result": "repeat", "then": {"result": "added", "target": agreed_add},
         "target": {**after["add"], "digest": digest(DST, r12["content"]), "group": []}}]}

    m["lookup-request"] = {"protocol": P, "op": "lookup", "pair": "p1", "store": DST, "items": [
        {"op_id": ops[1][1]["op_id"]}, {"target": 31}, {"target": 7, "compare": r9b}, {"target": 9}, {"target": 77}]}
    m["lookup-answer"] = {"protocol": P, "side": "holomem", "base_id": DST, "epoch": 7, "generation": GEN,
                          "last_op": ops[-1][1]["op_id"], "items": [
        {"op_id": ops[1][1]["op_id"], "receipt": {"kind": "add", "result": "added", "target": agreed_add},
         "target_now": {**after["add"], "digest": digest(DST, r12["content"]), "group": []}},
        {"target": 31, "state": {**after["add"], "digest": digest(DST, r12["content"]), "group": []}},
        {"target": 7, "state": {**after["change"], "digest": digest(DST, r9b["content"]), "group": []},
         "compare": "same"},
        {"target": 9, "state": {"fact_id": 9, "status": "forgotten", "digests": [digest(DST, r4["content"])]}},
        {"target": 77, "state": {"fact_id": 77, "status": "unknown"}}]}

    # promote of inbox #31 into the main store: three requests, each to the store it writes
    shown = state(DST, 31, 40, r12)
    m["export-promote-request"] = {"protocol": P, "op": "export", "pair": "p1", "generation": GEN, "store": DST,
                                   "purpose": "promote", "linked": [], "candidates": True}
    p_add = write_op(DST, MAIN, 31, 40, d(r12), "promote_add", None, epoch=4)
    m["promote-add-request"] = {"protocol": P, "op": "apply", "pair": "p1", "generation": GEN, "epoch": 4,
                                "src_side": "holomem", "dst_base": MAIN, "ops": [
        {"op_id": p_add, "kind": "promote_add", "src": f"{DST}:31@40", "src_fingerprint": d(r12), "revision": r12}]}
    main77 = state(MAIN, 77, 90, r12)
    p_bind = write_op(DST, DST, 31, 40, d(r12), "promote_bind", expected_target(DST, shown))
    m["promote-bind-request"] = {"protocol": P, "op": "apply", "pair": "p1", "generation": GEN, "epoch": 7,
                                 "src_side": "holomem", "dst_base": DST, "ops": [
        {"op_id": p_bind, "kind": "promote_bind", "src": f"{DST}:31@40", "src_fingerprint": d(r12), "target": 31,
         "expect": shown, "main": f"{MAIN}:77@90", "main_op": p_add}]}
    p_clear = write_op(DST, DST, 31, 40, d(r12), "promote_clear", expected_target(DST, shown))
    m["promote-clear-request"] = {"protocol": P, "op": "apply", "pair": "p1", "generation": GEN, "epoch": 7,
                                  "src_side": "holomem", "dst_base": DST, "ops": [
        {"op_id": p_clear, "kind": "promote_clear", "src": f"{DST}:31@40", "src_fingerprint": d(r12), "target": 31,
         "expect": shown, "bind_op": p_bind}]}
    m["promote-add-answer"] = {"protocol": P, "side": "holomem", "base_id": MAIN, "epoch": 4, "generation": GEN,
                               "results": [{"op_id": p_add, "result": "added",
                                            "target": {**main77, "digest": digest(MAIN, r12["content"]), "group": []}}]}
    m["promote-bind-answer"] = {"protocol": P, "side": "holomem", "base_id": DST, "epoch": 7, "generation": GEN,
                                "results": [{"op_id": p_bind, "result": "bound", "target": shown}]}
    m["promote-clear-answer"] = {"protocol": P, "side": "holomem", "base_id": DST, "epoch": 7, "generation": GEN,
                                 "results": [{"op_id": p_clear, "result": "moved",
                                              "target": {"fact_id": 31, "status": "forgotten"}, "scrub": "done"}]}

    # the owner forgets the promoted fact in the main store: the forget goes back to the source over the link
    back = write_op(MAIN, SRC, 77, 90, fingerprint(MAIN, r12), "forget", f"{SRC}:12@12|{digest(SRC, r12['content'])}",
                    epoch=8)
    m["forget-back-request"] = {"protocol": P, "op": "apply", "pair": "p1", "generation": GEN, "epoch": 8,
                                "src_side": "holomem", "dst_base": SRC, "ops": [
        {"op_id": back, "kind": "forget", "src": f"{MAIN}:77@90", "src_fingerprint": fingerprint(MAIN, r12),
         "target": 12, "identity": {"version_id": 12, "digest": digest(SRC, r12["content"])}, "expect_group": []}]}

    m["error"] = {"protocol": P, "error": {"code": "bad_request"}}
    m["receipt-row"] = {"op_id": ops[1][1]["op_id"], "pair": "p1", "generation": GEN, "kind": "add",
                        "src_side": "hermes", "src_base": SRC, "src_fact_id": 12, "src_version_id": 12,
                        "dst_base": DST, "target_fact_id": 31, "target_version_before": None,
                        "target_version_after": 40, "target_fp_after": after["add"]["fingerprint"],
                        "target_status_after": "current", "target_digest_after": digest(DST, r12["content"]),
                        "target_group_after": "[]", "peer": None, "result": "added", "flags": "",
                        "at": "2026-12-10 10:00:00"}
    return m


MARKER = "Marker 9e2d: this text must never be echoed."


def control() -> bytes:
    """A valid apply request (two operations); every dirty input is this request with one defect."""
    r = rev(MARKER)
    r2 = rev("Marker 9e2d: the test fan is quiet.")
    t = state(DST, 7, 9, rev("Marker 9e2d: the test fan is loud."))
    body = {"protocol": P, "op": "apply", "pair": "p1", "generation": GEN, "epoch": 7, "src_side": "hermes",
            "dst_base": DST, "ops": [
                {"op_id": write_op(SRC, DST, 12, 12, fingerprint(SRC, r), "add", None), "kind": "add",
                 "src": f"{SRC}:12@12", "src_fingerprint": fingerprint(SRC, r), "revision": r},
                {"op_id": write_op(SRC, DST, 14, 15, fingerprint(SRC, r2), "change", expected_target(DST, t)),
                 "kind": "change", "src": f"{SRC}:14@15", "src_fingerprint": fingerprint(SRC, r2), "revision": r2,
                 "target": 7, "expect": t}]}
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def dirty() -> dict[str, bytes]:
    """name -> bytes; tests/test_bridge_fixtures.py undoes each defect and must get control() back."""
    ok = control()
    text = ok.decode("utf-8")
    one = lambda a, b: text.replace(a, b, 1).encode("utf-8")  # noqa: E731
    assert all(text.count(a) >= 1 for a in ('"kind": "add"', '"epoch": 7', '"expect": {"fact_id": 7'))
    return {
        "control-valid.json": ok,
        "empty.txt": b"",
        "whitespace.txt": bytes([32, 10, 9, 10]),
        "truncated.json": ok[: len(ok) // 2],
        "trailing-garbage.json": ok + bytes([10]) + b'{"protocol": "bridge/1"}',
        "bom.json": bytes([0xEF, 0xBB, 0xBF]) + ok,
        "not-object.json": b"[" + ok + b"]",
        "duplicate-keys.json": one('"op": "apply"', '"op": "apply", "op": "apply"'),
        "nan.json": one('"epoch": 7', '"epoch": NaN'),
        "lone-surrogate.json": one("Marker 9e2d:", "Marker 9e2d " + chr(92) + "ud800:"),
        "wrong-protocol.json": one('"protocol": "bridge/1"', '"protocol": "bridge/2"'),
        "unknown-field.json": one('"op": "apply"', '"op": "apply", "note": "' + MARKER + '"'),
        "unknown-field-op.json": one('"kind": "add"', '"kind": "add", "note": "' + MARKER + '"'),
        "unknown-field-revision.json": one('"status": "current"}', '"status": "current", "note": "' + MARKER + '"}'),
        "unknown-field-expect.json": one('"expect": {"fact_id": 7', '"expect": {"note": "' + MARKER + '", "fact_id": 7'),
        "unknown-op.json": one('"kind": "add"', '"kind": "rewrite"'),
    }


# Inputs that are not UTF-8 text are not kept as files: the repository root is the Claude plugin directory, whose
# validator reads every file as UTF-8 text and sends any other to a manual review. They are described here, as text,
# and built from control-valid.json by the test (and by any implementation's test) when it runs.
DERIVED = {
    "bad-utf8": {"from": "control-valid.json", "code": "bad_request", "replace_utf8": "this text",
                 "with_hex": (b"this t" + bytes([0xC3, 0x28]) + b"xt").hex()},
    "utf16": {"from": "control-valid.json", "code": "bad_request", "encode": "utf-16"},
}


def build_derived(spec: dict, source: bytes) -> bytes:
    if "encode" in spec:
        return source.decode("utf-8").encode(spec["encode"])
    return source.replace(spec["replace_utf8"].encode("utf-8"), bytes.fromhex(spec["with_hex"]), 1)


def main(out: Path) -> None:
    (out / "messages").mkdir(parents=True, exist_ok=True)
    for old in (out / "messages").glob("*.json"):
        old.unlink()
    data = vectors()
    (out / "vectors.json").write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8",
                                      newline="\n")
    msgs = messages()
    for name, body in msgs.items():
        (out / "messages" / f"{name}.json").write_text(json.dumps(body, ensure_ascii=False, indent=1) + "\n",
                                                       encoding="utf-8", newline="\n")
    (out / "dirty").mkdir(exist_ok=True)
    for old in (out / "dirty").iterdir():
        old.unlink()
    for name, raw in dirty().items():
        raw.decode("utf-8")  # every stored input is UTF-8 text (see DERIVED)
        assert b"\0" not in raw
        (out / "dirty" / name).write_bytes(raw)
    built = {name: build_derived(spec, control()) for name, spec in DERIVED.items()}
    assert all(raw != control() for raw in built.values())
    (out / "dirty-derived.json").write_text(json.dumps(DERIVED, ensure_ascii=False, indent=1) + "\n",
                                            encoding="utf-8", newline="\n")
    print(f"{len(data['op_ids'])} op_ids, {len(data['fingerprints'])} fingerprints, {len(msgs)} messages -> {out}")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
