# Fact bridge protocol `bridge/1`

Status: **draft for implementation** (phase F0). Nothing here is implemented yet; each rule names the test that will
hold it (section 15). The same text goes to both plugins' `docs/bridge.md`; the two plugins share this
specification and its fixtures, never code.

Two independent memory plugins keep facts in their own SQLite stores: **holographic-memory** (`holomem`, for Claude
Code, Codex and other local agents) and **holographic** for Hermes. `bridge/1` lets a person pass chosen facts from
one to the other, keep them in step when they change, and make *forget* reach every copy. Neither plugin imports the
other: each implements two endpoints (`export`, `apply`) over its own store, and holomem adds the orchestrator that
runs them (`holomem bridge sync`).

The words **must**, **must not**, **should** and **may** are normative.

## Contents

1. Terms
2. Ground rules
3. Stores, identity, addresses
4. What a fact carries: revision, fingerprint, digest
5. Approval: batches, owner, rules
6. Wire format and transport
7. `export`
8. `apply`: operations, receipts, idempotency
9. The orchestrator: journal, links, a run
10. Epoch and generation: restored backups
11. Comparison rules
12. Forget: confirmation, merges, cleanup
13. Promote (PC inbox → main store)
14. Privacy: where text may be
15. Test catalogue
16. Fixtures
17. Limits of v1

## 1. Terms

| Term | Meaning |
|---|---|
| side | one plugin installation: `holomem` or `hermes` |
| store | one SQLite file of a side (`memory_store.db`, a per-user or per-chat store of Hermes, an inbox) |
| `base_id` | the identity of one store (3.1) |
| address | `base_id:fact_id` — a fact in one store; with a version: `base_id:fact_id@version_id` |
| pair | a configured bridge between named source stores of one side and one receiving store of the other, per direction |
| generation | a number of the pair, raised when the pair is re-bound after a restore (10.3); part of every `op_id` |
| pair key | 32 random bytes the orchestrator keeps for one generation of a pair; keys `op_id` |
| revision | the transferred fields of a fact at one moment (4.1) |
| fingerprint | a keyed hash of a revision, in the key of the store it was read from (4.2) |
| digest | the tombstone hash of a text, in the key of the store it was read from (4.3) |
| link | the orchestrator's record that a source fact and a receiver fact are the same fact (9.2) |
| agreed state | the source and receiver revisions a link last saw in step: version ids, fingerprints, status, dates |
| receipt | a text-free row the receiver writes in the same transaction as an operation (8.3) |
| run | one `holomem bridge sync` of one pair |
| epoch | a per-pair counter in every store of the pair, raised once at the start of each run (10.1) |
| inbox | holomem's receiving store `~/.holographic/bridge/<pair>/inbox.db`: quarantine, no recall |
| received store | Hermes's receiving store `$HERMES_HOME/holographic-bridge/<pair>.db`: recalled only for the owner |
| owner | the person the pair belongs to: on Hermes a user id from the gateway's trusted context; on the PC the local session |

## 2. Ground rules

1. **Writes go through each plugin's own write handlers**, the code the agent's tools use (screen, merge check,
   past versions, tombstones, caches), never through raw SQL into another plugin's file.
2. **No fact text outside the two stores and the pipe between them.** Text is never in argv, environment, stderr,
   log lines, the orchestrator's journal, receipts, approvals, the dream queue, `--dry-run` output, `check`, `status`
   or error answers (14).
3. **Answers are codes, ids, version numbers and keyed hashes.** A refusal names a code from 8.6, never the text or a
   handler's message (a screen's message may quote the text).
4. **The receiver decides.** Every check that guards a write (tombstone, closed versions, expected state, merge
   membership) runs again inside the receiver's write transaction; the orchestrator's view is a plan, not a proof.
5. **Approval to send is not confirmation of truth.** No operation of `bridge` records `confirmed` or adds to
   `fact_confirmations`.
6. **Additive schema only.** New tables (3.4, 5, 8.3) are ignored by older releases; an older release opening the
   file keeps working.

## 3. Stores, identity, addresses

### 3.1 `base_id`

Neither plugin has a store identity today (checked against holomem 0.13.1 and holographic 0.46.0: `meta` holds
`schema_version`, `history_schema`, `entity_rules`, `hrr_dim`, `tombstone_key`, and on Hermes `graph_backfilled`;
see `tests/fixtures/bridge/schema-*.json`). `bridge/1` adds the meta key **`bridge_store_id`**: 32 lowercase hex
characters from a CSPRNG, written with `INSERT OR IGNORE` by the first bridge write to the store (`begin_run`,
8.2) and never changed afterwards.

- A store without the key has `base_id` **none**: `check` shows `store_id: none (not used by bridge yet)` and
  every read-only command still works (T-ID-01).
- A file copy carries the key along. A pair whose two ends report the same `base_id` is refused with `same_store`
  (T-ID-02). Two source stores of one pair with the same `base_id`: `same_store` as well.
- A dump of the base tables restored into a new file (backup scripts do this; it restores `meta` and
  `sqlite_sequence`) keeps the key, the tombstone key and the counters: identity alone does not detect a restore; the
  epoch does (10).

### 3.2 Addresses

Every place that names a fact — links, receipts, approvals, batches, dream questions, `status`, logs — uses the
address `base_id:fact_id` (version: `base_id:fact_id@version_id`), never a bare `#12`: a Hermes side may have several
stores, and `#12` in each is a different fact (T-ID-03). Shown to a person, an address may be shortened to the
store's label (`profile`, `inbox`, …) and the number.

### 3.3 Which stores take part

| Side | Source (what may be sent) | Receiver (where received facts are written) |
|---|---|---|
| hermes | the stores the pair names; by default the profile store. Stores the user set apart (`scope` user / chat / thread) are **not** sent unless the pair names them | the **received store** `$HERMES_HOME/holographic-bridge/<pair>.db` |
| holomem | the global store; project stores only when named | the **inbox** `~/.holographic/bridge/<pair>/inbox.db` |

- Neither receiving store lives where its own side or a dream lists stores: not under `holographic-users/`,
  `holographic-chats/` (Hermes lists those, `__init__.py:1483-1485`) nor under `~/.holographic/projects/`
  (agent-dreaming takes every `projects/*.db` as a profile). T-PRIV-07.
- **Invariant v1:** nothing moves from the Hermes received store into a store of wider audience, by any path. Only
  holomem's inbox has a way on (`promote`, 13), because on the PC the main store has the same readers.
- A receiving store is never also a source. `export` from it is refused with `not_a_source` (T-ID-04).

### 3.4 Tables `bridge/1` adds

In every store that takes part, created by the first bridge write (`CREATE TABLE IF NOT EXISTS`), none holding
text:

| Table | Where it is used | Section |
|---|---|---|
| `bridge_receipts` | receivers | 8.3 |
| `bridge_approvals`, `bridge_batches`, `bridge_rules` | sources | 5 |

and the meta keys `bridge_store_id`, `bridge_epoch:<pair>`, `bridge_generation:<pair>`. The plan named one new table (receipts); the three
source tables follow from its own rules: the export filter must read approvals and rules **in the same snapshot** as
the facts (5.4), so they live in the source store, not in a file beside it. `forget` deletes the forgotten fact's
approval rows in its own transaction (T-FGT-09).

## 4. What a fact carries

### 4.1 Transferred fields (a revision)

| Field | From | Note |
|---|---|---|
| `content` | current or head version | the text, exactly as stored |
| `category` | fact / version | changes in place, without a new version (`store.py` update) |
| `tags` | the plain part of `tags` (before `keywords: `) | changes in place |
| `keywords` | the part after the `keywords: ` marker | changes in place; same marker on both sides |
| `entities` | names linked to the fact, as `entities.name` | sorted by the store's own name key; may grow on a repeated `add` without a new version |
| `origin` | `src_origin` of the version | `said` / `confirmed` / `inferred` / null |
| `valid_from`, `valid_to`, `valid_to_exact` | the version | dates `YYYY-MM-DD` |
| `status` | `current` or `ended` | other statuses are never sent as a revision (7.2) |

Not transferred: trust, counters (`retrieval_count`, `helpful_count`, `unhelpful_count`), confirmations, every
`src_*` field but `origin`, `src_workspace`, HRR vectors, embeddings, experience rows, entity aliases. The receiver
writes its own source fields: `via=bridge`, `platform=<sending side>`, `session_id=<op_id>`, `origin` from the
revision (T-APL-08).

### 4.2 Fingerprint

`version_id` alone does not pin what was approved: category, tags, keywords and names change in place, and `end`
keeps the head's id. A **fingerprint** covers every transferred field:

```
canonical  = a JSON array (not an object), UTF-8, ensure_ascii off, separators "," and ":" without spaces:
             ["rev/1", content, category, tags, keywords_sorted_casefold, entity_keys_sorted,
              origin_or_null, valid_from_or_null, valid_to_or_null, valid_to_exact_bool, status]
fp_key     = HMAC-SHA256(tombstone_key, "bridge-fingerprint/1")
fingerprint = "f1:" + hex(HMAC-SHA256(fp_key, canonical))
```

- Keyed, so a fingerprint stored outside the text does not confirm a guessed text (the same reason tombstones are
  HMACs). A fingerprint is comparable only with fingerprints **of the same store** (T-REV-02).
- `content` is taken as stored (no normalisation): a changed comma is a new revision.
- The orchestrator keeps the source's fingerprints and the receiver's fingerprints of a link separately and never
  compares one with the other.

### 4.3 Digest

The tombstone hash a store already writes on forget: `HMAC-SHA256(tombstone_key, normalize(text))`, `normalize` =
NFKC, casefold, whitespace collapsed, end punctuation `.!?;,` stripped — identical in both plugins
(`history.py:normalize`, `digest`). `export` gives the digest of every revision it sends (`digest`), so a link keeps
the digests of all revisions it carried, and a later tombstone of the source can be matched against them (12.1). The
tombstone key never leaves its store.

## 5. Approval: batches, owner, rules

Three actions, never folded into one (T-APR-01):

| Action | Who | Effect |
|---|---|---|
| **approve sending** | owner, on the source's side | the revision may leave the source store |
| **allow moving on** | owner, PC only | an inbox fact may be promoted into the main store (13) |
| **confirm truth** | anyone, the usual `confirmed` feedback | not part of bridge |

### 5.1 Batches

Candidates are shown in **batches** of at most 10 facts of one topic (entity or category), by the dream of the
sending side (`bridge candidates --json` gives addresses and fingerprints, the dream loads the text only to show
it). A batch is recorded when shown:

```sql
CREATE TABLE IF NOT EXISTS bridge_batches (
    batch_id  TEXT PRIMARY KEY,          -- random hex
    pair      TEXT NOT NULL,
    items     TEXT NOT NULL,             -- JSON [[ordinal, "base_id:fact_id", "f1:…"], …], fixed at showing
    shown_at  TEXT NOT NULL,
    state     TEXT NOT NULL DEFAULT 'open'   -- open / resolved / expired
);
```

- The dream's queue keeps addresses and fingerprints only; the text is loaded at the moment of showing, so a forget at
  the source leaves no copy in the queue (T-APR-09).
- The person is told, with the first batch, that the text shown enters the model's context and the history of the
  DM (Hermes) or the session (PC).
- A dream that skips nights with nothing to do (Hermes's pre-check) counts pending bridge candidates as work
  (T-APR-10). Without a configured pair the bridge step of a dream says nothing.

The answer ("all", "all but 3", "none", "never such") is resolved against `items` as stored, not against a batch built
again (T-APR-02). An item whose current fingerprint differs from the stored one is **not** approved even if the answer
covers it: it becomes `changed_since_approval` and returns as a new question (T-APR-03).

### 5.2 Approvals

```sql
CREATE TABLE IF NOT EXISTS bridge_approvals (
    pair        TEXT NOT NULL,
    fact_id     INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,           -- the approved revision
    batch_id    TEXT,
    decision    TEXT NOT NULL,           -- send / exclude
    decided_at  TEXT NOT NULL,
    decided_by  TEXT NOT NULL,           -- the owner id that answered (Hermes user id, or 'local')
    PRIMARY KEY (pair, fact_id, fingerprint)
);
```

- An approval names one revision. A later revision of the same fact needs its own approval (`newer_unapproved`,
  11), except the changes that carry no new text or names (T-APR-04):
  - an **end**: the current revision, with `status` set back to `current`, `valid_to` to null and `valid_to_exact`
    to true, has the link's agreed fingerprint — `export` checks exactly that, with fingerprints only;
  - a **revert** back to a revision approved before: its approval row is still there (rows are per fingerprint);
  - a **forget**: it carries no revision at all.
- Withdrawing an approval stops new revisions, never the forget of copies already sent (T-APR-05).

### 5.3 Who may answer

`bridge resolve` accepts an answer only from the owner:

- Hermes: only through a handler that reads the author from the gateway's trusted turn context (user id, platform,
  chat type and id), in the owner's DM with the agent; text of the message is not trusted to name the author. A cron
  job, a subagent or a turn without identity cannot resolve (`not_owner`, T-APR-06).
- holomem: the local session that runs the dream skill.

### 5.4 Rules of a pair

```sql
CREATE TABLE IF NOT EXISTS bridge_rules (
    pair      TEXT NOT NULL,
    direction TEXT NOT NULL,             -- 'hermes->holomem' / 'holomem->hermes'
    kind      TEXT NOT NULL,             -- exclude_entity / exclude_category
    value_key TEXT NOT NULL,             -- entity name key / category, compared exactly
    added_at  TEXT NOT NULL,
    from_batch TEXT,                     -- the answer "never such" it came from
    PRIMARY KEY (pair, direction, kind, value_key)
);
```

- `exclude_entity` matches the plugin's entity name key exactly (the key both plugins compute for entities);
  `exclude_category` matches the category exactly. No fuzzy match.
- An entity name is a hash-free plain key here because it is a name the owner chose to exclude; it is shown by
  `check` (T-APR-07).
- **Rules are applied with the fingerprint, in the export snapshot** (7.1): a rule added after approval excludes the
  fact (`excluded`) even though the approval stands (T-APR-08).
- Relevance ("not about you": someone else's devices, servers, people outside the owner's circle) is a suggestion
  the dream makes with its reason; nothing is excluded without the owner's answer in v1.

## 6. Wire format and transport

### 6.1 Messages

- One JSON document per call, UTF-8 **bytes** on stdin / stdout; no BOM; at most 8 MiB; LF line ends irrelevant.
- Every request and answer has `"protocol": "bridge/1"`. A different value: `protocol_mismatch`, nothing read
  further (T-WIRE-01).
- Unknown keys in a request are refused (`unknown_field`), not dropped: a newer orchestrator's condition must not be
  silently ignored by an older endpoint (as holomem's tools refuse unknown arguments) (T-WIRE-02).
- Invalid UTF-8, a BOM, UTF-16, a truncated document, an empty or blank stdin, data after the document, a document
  that is not an object, a key given twice in one object, `NaN` / `Infinity`, a `\ud800`-style lone surrogate in a
  string: `bad_request`, nothing written, and the answer does not echo any part of the input (T-WIRE-03, fixtures
  `dirty/*`; `dirty/control-valid.json` is the same request clean and must be accepted, so each other file fails for
  its own reason).

Error answer (exit code 2):

```json
{"protocol": "bridge/1", "error": {"code": "bad_request"}}
```

Exit codes: 0 — answered (individual operations may still have failed, see their `result`); 2 — request refused as a
whole; 3 — store not usable (missing, too new, locked beyond the timeout); 4 — pair frozen. Nothing else is printed;
stderr carries at most one line `bridge: <code>`.

### 6.2 Endpoints and launchers

| Side | Command | Notes |
|---|---|---|
| holomem | `holomem bridge export|apply --db <path> --pair <name>` | through the same launcher as the installed plugin (`uv run` of the Claude Code plugin, or `uv tool`); the orchestrator never assumes `holomem` is on PATH |
| hermes | `python -m <launcher> export|apply --hermes-home <dir> --db <path> --pair <name>` | a public launcher of the plugin that loads Hermes core and the plugin as a package; profile and store path are explicit arguments, never guessed; no site-specific wrapper |

- The store path and profile are checked **before** the store is opened for writing (Hermes runs DDL on open): a
  missing file is `no_store` (only `apply` to a receiving store may create it, with `--create`), a history newer than
  the endpoint knows is `store_too_new` (T-WIRE-04).
- A child process the orchestrator starts gets the request through a pipe (`stdin=PIPE`), never `DEVNULL`, and its
  bytes are decoded as UTF-8 explicitly, independent of the console code page (T-WIRE-05).

### 6.3 ssh

`ssh -o BatchMode=yes -o ConnectTimeout=15 -T <host> <fixed command>`; the remote command is fixed by the pair's
configuration and carries no text; the request goes through the pipe. A timeout or a non-zero ssh exit is
`transport_failed`; the operations in flight become `sent` (unknown outcome) and are recovered by receipt lookup
(9.4) (T-WIRE-06).

| Layout | v1 |
|---|---|
| 1. Hermes and Claude/Codex on one PC | supported: two local launchers |
| 2. Hermes on a VPS, Claude/Codex on the PC | supported (pilot): the PC runs, Hermes is reached by ssh |
| 3. Both on one VPS | not supported yet |
| 4. Hermes on the PC, Claude/Codex on a VPS | not supported yet |

## 7. `export`

### 7.1 Request

```json
{"protocol": "bridge/1", "op": "export", "pair": "p1", "generation": 1,
 "stores": ["<base_id>"],
 "linked": [{"fact_id": 12, "agreed_version": 40, "agreed_fingerprint": "f1:…"}],
 "candidates": true}
```

`linked`: the source facts the orchestrator has links for. `candidates`: also list approved facts not yet linked.

### 7.2 Answer

Read in **one read transaction** (one snapshot): facts, approvals, rules and tombstones. For every fact asked for or
approved:

| `status` | Meaning | Text? |
|---|---|---|
| `current` / `ended` | the fact; `revision` and `digest` included | yes, only if its fingerprint is approved (or the change needs no approval, 5.2) |
| `newer_unapproved` | linked, but its revision moved on and the new one is not approved | no |
| `changed_since_approval` | approved, never sent, and it changed since | no |
| `excluded` | a rule or a `exclude` decision covers it | no |
| `merged_into` | merged into another fact; `into` = address | no |
| `forgotten` | tombstone; `digests` = its tombstone digests | no |
| `unknown` | no such fact and no tombstone | no |

```json
{"protocol": "bridge/1", "side": "hermes", "base_id": "…", "epoch": 7,
 "facts": [{"fact_id": 12, "status": "current", "version_id": 40, "fingerprint": "f1:…", "digest": "…",
            "revision": {"content": "…", "category": "general", "tags": "", "keywords": [], "entities": [],
                         "origin": "said", "valid_from": null, "valid_to": null, "valid_to_exact": true,
                         "status": "current"},
            "history_since_agreed": [{"version_id": 41, "status": "changed", "fingerprint": "f1:…"}]}]}
```

- Fingerprint, approvals and rules are evaluated in the same snapshot the packet is built from (T-EXP-01). A text is
  emitted only after all three passed.
- `history_since_agreed` lists the source's versions after the agreed one by id, status and fingerprint (no text),
  so the orchestrator can tell `revert` and `resume` from a new change (11).
- Nothing but `export`'s stdout carries text; it is read into memory by the orchestrator and never stored (T-EXP-02).

## 8. `apply`

### 8.1 Request

```json
{"protocol": "bridge/1", "op": "apply", "pair": "p1", "generation": 1, "epoch": 7, "dst_base": "<base_id>",
 "ops": [{"op_id": "op1:…", "kind": "add", "src": "<base_id>:12@40", "src_fingerprint": "f1:…",
          "revision": {…}, "expect": null}]}
```

Operations run in order, **each in its own write transaction**, through the write handlers with the bridge source.
Every one first checks, inside its transaction: the pair is not frozen; `generation` is the store's
`bridge_generation:<pair>` (a lower one is `wrong_generation`; a higher one is accepted only by `begin_run`, which
records it — that is how a re-bind, 10.3, reaches a store); `epoch`, the value this run's `begin_run` set in this
store (or sets, when the request starts with it), equals `bridge_epoch:<pair>` (`epoch_mismatch` otherwise: the
store was restored inside the run); the receipt of `op_id` (8.4).

### 8.2 Kinds

| Kind | Effect on the receiver | Guards inside the transaction |
|---|---|---|
| `begin_run` | raise `bridge_epoch:<pair>` by one | `expect_epoch` equals the stored value (10.1) |
| `lookup` | read only: the receipt of `op_id` and the current state of its target | — |
| `add` | new fact from `revision` | tombstone (`forgotten_match`), closed versions of any fact incl. `corrected` (`past_version` with `changed`, `ended`, `corrected`), merged copies: a hit is a refusal code, no row written |
| `link` | no write but the receipt: names an existing receiver fact as the copy | the receiver fact's text equals the revision's; no confirmations, no names added |
| `change` | new version of the target (`change`) | `expect` (8.5); tombstone; closed versions of **other** facts |
| `correct` | the target's version closed as `corrected` | `expect`; tombstone |
| `end` | close the target as `ended` with the op's `valid_to` and `valid_to_exact` | `expect` |
| `resume` | change of an ended target (`change` with `resume`) | `expect` names the ended head; tombstone |
| `revert` | the target's own `revert` (undo its last change, correction or end) | `expect`; the version made current again is the one in `restore_of` (8.5) |
| `forget` | the target's `forget` | 12.2 |
| `promote_add`, `promote_bind`, `promote_clear` | the three checkpoints of 13 | 13 |

The source fields written are `via=bridge`, `platform=<sending side>`, `session_id=<op_id>`, `origin` from the
revision; `confirmed` is never recorded (T-APL-08).

### 8.3 Receipts

```sql
CREATE TABLE IF NOT EXISTS bridge_receipts (
    op_id                 TEXT PRIMARY KEY,
    pair                  TEXT NOT NULL,
    generation            INTEGER NOT NULL,
    kind                  TEXT NOT NULL,
    src_side              TEXT NOT NULL,   -- holomem / hermes
    src_base              TEXT NOT NULL,
    src_fact_id           INTEGER,
    src_version_id        INTEGER,
    dst_base              TEXT NOT NULL,
    target_fact_id        INTEGER,
    target_version_before INTEGER,
    target_version_after  INTEGER,
    target_fp_after       TEXT,            -- receiver fingerprint after the operation
    result                TEXT NOT NULL,   -- a code of 8.6
    flags                 TEXT NOT NULL DEFAULT '',  -- comma list: target_forgotten, moved
    at                    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bridge_receipts_target ON bridge_receipts(dst_base, target_fact_id);
```

- Written in the **same transaction** as the operation, refusals included (a refusal is a result too: the repeat must
  return it without checking again) (T-RCP-01).
- No text, no fingerprint of the source's text beyond what `op_id` folds in.
- A receipt outlives the target's forget; the forget's transaction sets `target_forgotten` on every receipt of the
  target (T-RCP-02).
- An older release opening the store ignores the table (T-RCP-03).

### 8.4 `op_id` and repeats

```
op_id = "op1:" + hex(HMAC-SHA256(pair_key, JSON
        ["bridge-op/1", generation, src_base, dst_base, src_fact_id, src_version_id, src_fingerprint, kind,
         expected_target]))
expected_target = null (add, link) or "<dst_base>:<fact_id>@<version_id>|<receiver fingerprint>"
```

- Different for `add` and a later `end` of the same fact; different for two source stores that both have `#12` at
  version 12 (T-RCP-04); different for a new revision of metadata at the same `version_id` (T-RCP-05).
- A repeat with a known `op_id` writes nothing and answers the stored `result` plus the target's **current** state,
  `forgotten` included (T-RCP-06). That closes "the answer was lost, the receiver's text was changed since, the
  repeat brings the old text back" (T-RCP-07).
- `begin_run`: `op_id = HMAC(pair_key, ["bridge-run/1", generation, base_id, run_number])`.

### 8.5 Expected state

`expect` is `{"fact_id": f, "version_id": v, "fingerprint": "f1:…", "status": "current|ended", "valid_to": …}` of the
target as the link last agreed it. In the operation's transaction the receiver compares **all** of it with its
target (the version id through the plugin's own `expecting`; fingerprint, status and dates beside it). Any difference
is `changed_since` with the receiver's current version id and fingerprint, nothing written (T-APL-01: category
changed in place; T-APL-02: `end` kept the head id).

`restore_of` (on `change`, `resume`, `revert`): the receiver version the source's restore corresponds to. It lets the
write pass the "closed version of this text" check **only** for the target's own version named there; a closed version
of any other fact still refuses (`past_version`, T-APL-03).

### 8.6 Result codes

| Code | Meaning | Written? |
|---|---|---|
| `added`, `linked`, `changed`, `corrected`, `ended`, `resumed`, `reverted`, `forgotten` | done | yes |
| `epoch` | `begin_run` raised the epoch; `epoch` field holds the new value | yes |
| `repeat` | the `op_id` was applied before; `result` and `target` of then and now follow | no |
| `exists` | the same text is a current fact here: link it (`link`) | no |
| `forgotten_here` | the text matches a tombstone of this store | no |
| `past_version_here` | the text is a closed version (`changed`/`ended`/`corrected`) of a fact here | no |
| `merged_here` | the text is a merged copy of a fact here | no |
| `changed_since` | the target is not in the expected state | no |
| `target_merged` | the target was merged into another fact (`into`) | no |
| `target_forgotten` | the target is gone | no |
| `not_same_fact` | `forget`: the target's history does not hold the receipt's version, or the merge group changed | no |
| `screened` | the write screen refused the text (no reason given: the reason may quote it) | no |
| `already` | idempotent no-op (end of an ended fact, forget of a forgotten one) | receipt only |
| `frozen` | the pair is frozen here | no |
| `wrong_generation`, `wrong_store`, `epoch_mismatch` | request does not match the store | no |
| `no_store`, `store_too_new`, `not_a_source`, `same_store`, `not_owner` | set-up errors | no |
| `bad_request`, `unknown_field`, `unknown_op`, `protocol_mismatch` | the request | no |
| `transport_failed` | (orchestrator only) no answer | — |

## 9. The orchestrator

### 9.1 Journal

`~/.holographic/bridge/<pair>/journal.db`, SQLite, readable by the user only; never text.

- `pair`: name, generation, pair key (hex, the only secret), direction, source stores, receiver store, epochs last
  seen per `base_id`, frozen flag and reason.
- `intents`: `op_id`, kind, `src` address, `dst` address, expected state, state `planned` → `sent` → `confirmed` /
  `refused`, result code, `run`.
- `links` (9.2).
- `pending_cleanup`: per store, what is still to scrub (12.4).

### 9.2 Links

| Column | Meaning |
|---|---|
| `src`, `dst` | addresses; `origin_src`, `origin_dst` keep the first ones through merges until the owner decides |
| `kind` | `own` (created by `add`) / `foreign` (made by `link` to a fact the receiver already had) |
| `agreed_src_version`, `agreed_src_fp`, `agreed_dst_version`, `agreed_dst_fp`, `agreed_status`, `agreed_valid_from`, `agreed_valid_to` | the agreed state |
| `src_digests` | digests of every source revision the link carried (12.1) |
| `state` | `active`, `frozen` (with reason), `forget_pending`, `merge_question`, `unlinked` |

### 9.3 A run

1. Lock `journal.db` (an exclusive lock file beside it); a second run of the pair exits with `busy` (T-RUN-01).
2. `begin_run` on every store of the pair (sources too: an `apply` with only `begin_run`). Compare epochs (10.1).
3. Finish intents left `sent`: `lookup` each original `op_id` first (9.4).
4. Export the sources; read the receiver's linked targets (`lookup` of the targets).
5. Plan with the rules of 11, **in this order**: forgets → ends and other changes → new facts. A forget is planned
   before any write so that an old packet does not bring back what was forgotten (T-RUN-02).
6. Record each intent `planned` → `sent` before sending, `confirmed` after the answer.
7. Retry pending cleanup on every store (12.4), even when the run had no operations (T-CLN-01).
8. Report counts and codes; `0 operations` on a repeat after a successful run (T-RUN-03).

`--dry-run` stops after 5 and prints the plan as kinds, addresses and codes (T-PRIV-03).

`holomem bridge check` opens every store of the pair **read-only** (SQLite `mode=ro`) and the journal, and shows
each store's role (source / inbox / received store), plugin and history versions, `base_id` (or `none`), epochs
against the journal, link counts by state, pending forgets and cleanup, the pair's rules — no fact text, no write
(T-CHK-01). `holomem bridge setup` asks where each agent runs and prints commands and a config block for that
install; it writes nothing to any store (T-CHK-02).

### 9.4 Recovery after a timeout or a crash

- For every intent `sent`: `lookup` its **original** `op_id`, even if the target has changed or been forgotten since.
  A receipt → record its result and read the target's current state; this, not the plan, becomes the agreed state,
  and a newer local edit on the receiver is a separate change on the next comparison (T-RCV-01).
- No receipt → the operation did not happen: read the source's status again (it may be forgotten now) and the
  target's, then plan anew (T-RCV-02).
- After a crash inside a run: every intent the journal has as `confirmed` must still have its receipt; one missing
  means the receiver was rolled back inside the run → the pair freezes (`rolled_back`, T-EPO-05).

## 10. Epoch and generation

### 10.1 Epoch

`meta["bridge_epoch:<pair>"]`, in **every** store of the pair, raised by one at the start of each run (`begin_run`,
its own short transaction, with a receipt). `begin_run` carries the journal's value as `expect_epoch`; a store that
holds another value answers `epoch_mismatch` with its own value and writes nothing. The orchestrator keeps the last
value per `base_id`.

| Store's epoch vs. journal | Meaning | Action |
|---|---|---|
| equal | in step | raise, go on |
| lower | the store was restored from a backup taken before the last run | freeze the pair: read-only, question "re-bind the pair" |
| higher | another orchestrator or a lost answer to `begin_run` | `lookup` of the last `begin_run` `op_id`; still higher → freeze |

Only bridge writes the key, so ordinary writes and forgets never move it: a forget of a fact's last version does
not freeze the pair (T-EPO-01). `max(version_id)` is shown by `check` as a diagnostic only.

Why it suffices: a source backup taken before the run that sent `#12` has a lower epoch than that
run; after restoring it, a new `#12` and its forget, the source's epoch is lower than the journal's → frozen, no
forget is carried (T-EPO-02). A backup taken after the last run already holds everything links refer to: the run goes
on (T-EPO-04). Restore plus new local writes do not raise the epoch: still frozen (T-EPO-03).

### 10.2 Frozen pair

Nothing is written on either side; `export` and `lookup` still answer; `status` shows the reason; `forget` waits.
`check` names which store's epoch is behind.

### 10.3 Re-binding

`holomem bridge rebind <pair>` starts generation + 1 with a new pair key. Links are verified again: a link stays
only if the source revision's digest is one of `src_digests` **and** the receiver's receipt for the link's last
operation is present; others become `unlinked` and their facts are candidates again (T-EPO-06). No forget is carried
across a re-bind on its own.

## 11. Comparison rules

Compared with the **agreed state** of the link, never with `version_id` alone.

| # | Source now (vs. agreed) | Receiver now (vs. agreed) | Operation / outcome | Test |
|---|---|---|---|---|
| 1 | new fact, approved, unlinked | — | `add`; `exists` → `link` (`kind=foreign`) | T-CMP-01 |
| 2 | new fact, but the receiver refuses it: `forgotten_here`, `past_version_here` (a closed version of **another** fact) or `merged_here` | — | question; nothing written | T-CMP-02 |
| 3 | `change` (new text), approved | unchanged | `change` with `expect` | T-CMP-03 |
| 4 | `correct`, approved | unchanged | `correct` with `expect` | T-CMP-04 |
| 5 | `end` (no new text) | unchanged | `end` with the source's `valid_to`; no approval needed | T-CMP-05 |
| 6 | `change` after `end` (resume), approved | ended as agreed | `resume` | T-CMP-06 |
| 7 | `revert` back to a revision the link agreed earlier | still at the matching later version | `revert` with `restore_of`; no approval needed | T-CMP-07 |
| 8 | `revert` to a revision never agreed | — | treated as a change: needs approval (`newer_unapproved`) | T-CMP-08 |
| 9 | changed | changed differently | question (two different edits) | T-CMP-09 |
| 10 | changed | changed to the same revision (dates may differ) | adopt both as agreed, silently; `valid_from`/`valid_to` differing only: keep each side's, no operation | T-CMP-10 |
| 11 | unchanged | changed locally | one-way pair: nothing; the link is marked `diverged` in `status`, and the next source edit is row 9. Two-way pair: a change of the reverse direction | T-CMP-11 |
| 12 | the receiver's change came from this bridge (receipt) | — | echo: equal to `agreed_dst_fp` → nothing | T-CMP-12 |
| 13 | changed, link `kind=foreign` | — | question first; written only after the owner's answer | T-CMP-13 |
| 14 | `merged_into` | — | question; the link keeps `origin_src` until answered | T-CMP-14 |
| 15 | — | target merged (`target_merged`) | question "forget the merged fact too?"; `origin_dst` kept | T-CMP-15 |
| 16 | forgotten, digest confirmed (12.1) | any | `forget` (a forget wins over an edit) | T-CMP-16 |
| 17 | forgotten, digest not confirmed | any | question; nothing deleted | T-CMP-17 |
| 18 | `excluded` / `newer_unapproved` | — | the link takes no changes; the copy already sent stays; a forget is still carried | T-CMP-18 |
| 19 | `unknown` | — | nothing destructive; link `frozen`, shown in `status` | T-CMP-19 |
| 20 | several edits between two runs | — | only the last state travels (v1 limit) | T-CMP-20 |

A foreign link (`kind=foreign`) carries **nothing** automatically — neither changes
(row 13) nor forget (12.3) — until the owner answers.

## 12. Forget

### 12.1 Confirmed identity

A forget is carried automatically only if all hold:

1. the source reports `forgotten` for the linked `fact_id`, with its tombstone digests;
2. at least one digest of the link's `src_digests` is among them — the forgotten fact is **the** fact the link carried,
   not a new fact under a reused id after a restore (T-FGT-01);
3. the pair is not frozen (10);
4. the link is `kind=own`.

Otherwise the forget becomes a question in `status` ("unlink, or forget there too?"), nothing deleted (T-FGT-02).

### 12.2 In the receiver's transaction

The receiver checks the epoch (8.1), that `target_version_after` of the link's last receipt is in the target's history
(`not_same_fact` otherwise), and the merge group: a target that is a merged copy answers `target_merged` (forgetting a
copy leaves the keep saying the same); a target that is a keep forgets its copies too, and lists them (T-FGT-03).

### 12.3 Foreign links and merges

A `foreign` link never deletes automatically: question "unlink, or forget here too" (T-FGT-04). A forget of a merged
copy on the source: question "forget the fact it was merged into as well?" (T-FGT-05).

### 12.4 Cleanup, store by store

A forget's file rewrite may be left `scrub: pending` (another process holds the file). The orchestrator keeps it in
`pending_cleanup` and retries on every run. The report states separately: fact deleted / file rewritten / backup
history rewritten / dream caches cleaned (T-CLN-02). Each store is cleaned by **its own** tombstones: forgetting
`inbox:#12` leaves `main:#12` alone (T-CLN-03). On Hermes, a forget written by the endpoint process must not be
recalled by a running gateway that holds caches: its next read checks `data_version` and drops cached rows of facts
gone (T-CLN-04). A failure to rewrite backup history is reported as `backup: pending`, never as done (T-CLN-05).

### 12.5 Bound of the promise

Convergence **after a successful run**: while a side is offline, an answer was lost, or a promote is unfinished, the
forget is `pending` in `status`. A packet already in flight may be applied after the source forgot the fact; the next
run carries the forget (T-FGT-06). Not covered: text an external embedding or rerank service already received, old
model answers, transcripts, `hermes backup` archives. The holomem inbox builds no vectors; once a fact is promoted, the
main store's own settings apply (an embedding provider there receives it).

## 13. Promote (PC inbox → main store)

Only on holomem, only on the owner's "allow moving on", bound to the inbox revision shown (`expect` with its
fingerprint): a revision that changed since the question is not moved (T-PRM-01).

| Checkpoint | Operation | Receipt |
|---|---|---|
| 1 | `promote_add`: the revision into the main store (all `add` guards) | main store |
| 2 | `promote_bind` (`inbox`, `main` addresses): the link now points to the main fact; the inbox fact is marked as represented by it | inbox |
| 3 | `promote_clear`: forget of the inbox copy **with** the flag `moved` | inbox |

- `moved` is set **only by the transaction that itself deletes a still-existing inbox copy of the expected revision**
  (T-PRM-02). A cleanup is then not a user's forget, and it is not carried to the source.
- At checkpoint 3 the inbox copy already has a tombstone and no `moved` receipt: the user forgot it. Then the main
  copy is forgotten and the forget goes to the source (T-PRM-03).
- Until checkpoint 3 is confirmed, a forget from any side deletes **both** copies (T-PRM-04).
- A crash after each checkpoint, and a local forget between checkpoints, converge on the next run with no duplicate
  and no orphan (T-PRM-05).

## 14. Privacy: where text may be

| Place | Text? |
|---|---|
| source and receiving stores | yes |
| the pipe of `export` / `apply`, the orchestrator's memory while a run lasts | yes |
| the dream's moment of showing a batch, and so the model context and the chat or session history there | yes, the owner was told (5.1) |
| journal, receipts, approvals, batches, rules (names the owner excluded only), `status`, `check`, `--dry-run`, logs, stderr, error answers, argv, environment | **no** |

- **Received store on Hermes** is read only when the turn's author is the owner of the pair and the chat is the
  owner's DM with the agent, or a chat the owner added to `inbox_chats` (empty by default). Every read path checks it:
  prefetch, search, historical search, history, probe, a call by id, background tasks, cron. No identity (cron
  without a chat, a subagent) — no access (T-PRIV-01).
- In `scope=user` the active store follows the turn's author; the received store is attached per turn by the same
  check (T-PRIV-02).
- Ordinary actions on a received fact in the DM (change, add of a related fact, automatic extraction from the
  conversation about it) write to the received store, not the shared one (T-PRIV-04).
- The received store has embeddings and the spare embedding route **off** and no external rerank in v1: local text
  search only (T-PRIV-05).
- The output of ordinary tools and of importers is never reused by bridge (it may hold text) (T-PRIV-06).
- Questions about a similar fact are shown in the permitted context of its own store; the orchestrator gets codes
  and addresses.
- Both READMEs name who receives the text at each step: showing a batch (the model provider of the agent that runs
  the dream, and the chat or session history), reading a received fact in the DM (the Hermes agent's model provider),
  moving on into the PC's main store (its embedding provider, if configured), the ssh link (encrypted, no copy kept).

## 15. Test catalogue

Every test asserts the absence of **all** fixture texts (as bytes, UTF-8 and the console code page) wherever 14 says
"no" (helper `assert_no_text`). Each new test must fail without its fix (checked by reverting it); the report says
how.

| Id | Phase | Scenario | Expected |
|---|---|---|---|
| T-ID-01 | F1 | `check` on a store with no `bridge_store_id` | `store_id: none`; file unchanged byte for byte |
| T-ID-02 | F3 | pair whose two ends are copies of one file | `same_store`, nothing written |
| T-ID-03 | F3 | two Hermes source stores, both with `#12` | two links, two addresses, two receipts |
| T-ID-04 | F2 | `export` from a receiving store | `not_a_source` |
| T-REV-01 | F2 | category, keywords, a name changed in place | new fingerprint, same `version_id` |
| T-REV-02 | F2 | same revision in two stores | fingerprints differ (keyed) |
| T-APR-01 | F5 | approve sending | no confirmation row, origin kept |
| T-APR-02 | F5 | "all but 3" after the candidate list changed | resolved against stored `items` |
| T-APR-03 | F2 | approved item edited before export | `changed_since_approval`, no text |
| T-APR-04 | F2 | approved, sent, then `end` / `revert` to agreed / new text | end and revert travel; new text `newer_unapproved` |
| T-APR-05 | F3 | approval withdrawn after sending, then forget | forget delivered |
| T-APR-06 | F5 | `resolve` from cron, subagent, group chat, another user | `not_owner` |
| T-APR-07 | F7 | `check` lists rules | rule keys shown, no fact text |
| T-APR-08 | F2 | rule added after approval | `excluded`, no text in stdout |
| T-APR-09 | F5 | source forgets a fact while its batch waits | queue holds no text; the item is dropped when shown |
| T-APR-10 | F5 | night with only bridge candidates | the dream runs and asks |
| T-CHK-01 | F7 | `check` on a pair | stores unchanged byte for byte; no fact text in output |
| T-CHK-02 | F7 | `setup` | no store written |
| T-WIRE-01..03 | F2 | wrong protocol; unknown field; `dirty/*` fixtures | codes as 6.1, nothing written, input not echoed |
| T-WIRE-04 | F2 | missing store; history newer | `no_store` / `store_too_new` before any DDL |
| T-WIRE-05 | F6 | Cyrillic, spaces in paths, cp866 console | bytes round-trip, no duplicate |
| T-WIRE-06 | F6 | ssh refused / times out (fake command) | `transport_failed`, intents `sent`, marker text absent |
| T-EXP-01 | F2 | edit between approval check and packet build | same snapshot: either all old or refused |
| T-EXP-02 | F2 | excluded and unapproved texts | absent from stdout, stderr, logs |
| T-APL-01 | F2 | `expect` with category changed in place | `changed_since`, nothing written |
| T-APL-02 | F2 | `expect` after a local `end` (same head id) | `changed_since` |
| T-APL-03 | F2 | `restore_of` naming another fact's version | `past_version_here` |
| T-APL-04 | F2 | `add` of a tombstoned text | `forgotten_here`, no row, no FTS entry at any moment |
| T-APL-05 | F2 | `add` of a `corrected` text | `past_version_here` |
| T-APL-06 | F2 | `link` | no new version, no confirmation, no new names |
| T-APL-07 | F2 | screen refuses | `screened`, no reason text |
| T-APL-08 | F1 | any write | `via=bridge`, `session_id=op_id`, no `confirmed` |
| T-RCP-01 | F1 | refusal | receipt written, repeat returns it |
| T-RCP-02 | F1 | forget of a target | receipt stays, `target_forgotten` |
| T-RCP-03 | F1 | store with the new tables opened by the previous release | opens, reads, writes |
| T-RCP-04 | F1 | two sources, same `#12` and `version_id` | two `op_id`, two receipts |
| T-RCP-05 | F3 | metadata revision after a lost answer | new `op_id`, sent once |
| T-RCP-06 | F1 | repeat `op_id` | nothing written; result and current state |
| T-RCP-07 | F3 | answer lost, receiver text edited, repeat | old text not back |
| T-RUN-01 | F3 | two runs at once | second `busy` |
| T-RUN-02 | F3 | packet with an add of a fact forgotten meanwhile | forget first; add refused |
| T-RUN-03 | F3 | repeat after success | `0 operations` |
| T-RCV-01 | F3 | answer lost after each kind | converges, no duplicate |
| T-RCV-02 | F3 | no receipt, source forgot meanwhile | nothing sent but the forget |
| T-EPO-01 | F3 | forget of a fact's last version | pair not frozen |
| T-EPO-02 | F3 | source restored before last run, new `#12`, forgotten | frozen, no forget |
| T-EPO-03 | F3 | restore plus new writes | still frozen |
| T-EPO-04 | F3 | restore of a backup after last run | run goes on |
| T-EPO-05 | F3 | receiver restored inside a run | missing receipt → frozen |
| T-EPO-06 | F3 | re-bind | links re-verified by digest and receipt |
| T-CMP-01..20 | F3 | rows of 11 | as the table |
| T-FGT-01 | F3 | tombstone without a link digest | question, no forget |
| T-FGT-02 | F3 | frozen pair, forget at source | `pending`, nothing deleted |
| T-FGT-03 | F2 | forget of a keep / of a copy | copies listed / `target_merged` |
| T-FGT-04 | F3 | foreign link, source forgets | question |
| T-FGT-05 | F3 | source forgets a merged copy | question |
| T-FGT-06 | F3 | packet in flight overtakes a forget | next run deletes |
| T-FGT-09 | F1 | forget | approval rows of the fact gone |
| T-CLN-01 | F3 | `scrub: pending`, empty run | retried |
| T-CLN-02 | F3 | report | four lines, each its own state |
| T-CLN-03 | F4 | `#12` in inbox and main | forgetting one keeps the other |
| T-CLN-04 | F4 | live Hermes gateway, forget from another process | no recall of the text |
| T-CLN-05 | F9 | backup history rewrite fails | `backup: pending` |
| T-PRM-01..05 | F4 | 13 | as listed there |
| T-PRIV-01 | F4 | received fact in a group chat by every read path | absent |
| T-PRIV-02 | F4 | `scope=user`, author changes per turn | attached only for the owner in DM / `inbox_chats` |
| T-PRIV-03 | F3 | `--dry-run` | kinds, addresses, codes only |
| T-PRIV-04 | F4 | edit / extraction about a received fact | written to the received store |
| T-PRIV-05 | F4 | received store with embeddings configured globally | no embedding or rerank request |
| T-PRIV-06 | F2 | importer output | never parsed by bridge |
| T-PRIV-07 | F4 | dreams list stores | inbox and received store not listed |

Acceptance criteria of the plan and their tests: repeat → T-RUN-03, T-RCP-06; crash anywhere incl. promote →
T-RCV-01, T-PRM-05; forget reaches both inbox and main and re-sending is refused → T-CMP-16, T-PRM-04, T-APL-04;
restored dump, changed `store_id`, tombstone without the digest → T-EPO-02..04, T-ID-02, T-FGT-01; unapproved and
excluded text nowhere → T-EXP-02, T-APR-08, T-PRIV-03; received fact not in groups → T-PRIV-01; newcomer set-up →
manual check of F7.

Manual acceptance on Windows (F6–F7), on a clean install of each supported layout: install → `setup` → one test fact
sent → a forget made while the PC was off is delivered by the next run; with Cyrillic text, a store path with spaces,
the console's own code page, and the ssh key used again after the laptop slept.

## 16. Fixtures

`tests/fixtures/bridge/` (see its `README.md`):

- `schema-holomem.json`, `schema-hermes.json` — the schema of an **empty store made by each plugin's own migration**
  (`scripts/bridge_schema_snapshot.py`): tables and columns, indexes, triggers, meta keys (the tombstone key as its
  shape). They record what `bridge/1` builds on: `facts` and `fact_versions` agree but for Hermes's
  `unhelpful_count` and `src_workspace`, Hermes has `entity_relations`, entity rules are 4 and 5. Regenerate when a
  migration changes; `tests/test_bridge_fixtures.py` fails until then.
- `messages/*.json` — one valid example of every request and answer above.
- `dirty/*` — inputs every endpoint must refuse without writing or echoing (6.1).

## 17. Limits of v1

- Only the last state between two runs travels (11, row 20).
- Facts with equal text that were never linked are not related by bridge; `delete_entity` stays local.
- Groups never see received facts on Hermes; there is no path to a shared store (3.3).
- Automatic relevance judgement without the owner is not in v1.
- Layouts 3 and 4 (6.3) are not supported.
