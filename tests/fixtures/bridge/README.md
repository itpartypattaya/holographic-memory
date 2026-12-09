# Fixtures of the bridge protocol (`docs/bridge.md`)

Shared by both plugins: hermes-plugin-holographic keeps a byte-for-byte copy. No real fact text: every text here is an
invented marker ("Marker 7f3a: …"), so a test can search for its bytes in places where text must not be.

| File | What it is | How it was made |
|---|---|---|
| `schema-holomem.json` | the schema of an empty store made by holographic-memory's own migration | `scripts/bridge_schema_snapshot.py holomem …` |
| `schema-hermes.json` | the same for holographic (Hermes) | `scripts/bridge_schema_snapshot.py hermes … <plugin checkout> <hermes-agent checkout>`, run with the Python of the Hermes venv |
| `vectors.json` | fingerprints, digests and `op_id`s from fixed test keys (sections 4.2, 4.3, 8.4) | `scripts/bridge_vectors.py` |
| `messages/*.json` | one valid example of each request and answer; `op_id`s of `add` and `end` in `apply-request.json` follow the formula with the test pair key | written from `vectors.json` |
| `dirty/*` | inputs an endpoint must refuse with `bad_request` / `unknown_field` / `unknown_op` / `protocol_mismatch`, writing nothing and echoing nothing; `control-valid.json` is the same request clean and must be accepted | written once; LF only (a checkout that turns LF into CRLF leaves each of them invalid for the same reason) |

Schemas were taken from holographic-memory 0.13.1 and holographic 0.46.0 (commit `f4e17a6`), both with SQLite 3.53.1 (holomem
under Python 3.12 through uv, Hermes under its venv's Python 3.11). `tests/test_bridge_fixtures.py` makes an empty store with
the current holographic-memory and fails when its schema no longer matches `schema-holomem.json`: a migration changed,
so regenerate the fixture (and read section 3.4 of the specification again). The Hermes schema is checked on that
plugin's side.
