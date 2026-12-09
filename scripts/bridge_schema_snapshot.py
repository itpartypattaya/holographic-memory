"""Reference schema of an empty store, as the plugin's own migration builds it (docs/bridge.md, "Fixtures").

    python scripts/bridge_schema_snapshot.py holomem <out.json>
    python scripts/bridge_schema_snapshot.py hermes <out.json> <hermes-plugin-holographic checkout> <hermes-agent checkout>

Opens a new file in a temporary folder through the plugin's MemoryStore (migrate=True: what a writer does on its
first open), then reads it back with plain sqlite3: every table with its definition and columns, every index and
trigger with its definition, and the meta keys; only the shadow tables of FTS5 virtual tables are left out. Secret or random values (tombstone_key) are written as their shape, not their value. Nothing is read from
a real store; the temporary folder is removed. Run with the interpreter that has the plugin's dependencies (numpy).
Read-only towards both repositories: hermes-plugin-holographic is imported, not changed.
"""

import importlib.util
import json
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

# meta values that are random per store or carry no schema meaning: their shape is kept, not the value
_MASK = {"tombstone_key": "hex32"}


def _open_holomem(db: Path) -> tuple[str, str]:
    repo = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(repo))
    import holomem
    from holomem.engine.store import MemoryStore
    store = MemoryStore(db, migrate=True)
    store.close()
    return "holographic-memory", holomem.__version__


def _open_hermes(db: Path, plugin: Path, core: Path) -> tuple[str, str]:
    sys.path.insert(0, str(core))
    name = "hermes_plugin_holographic"
    spec = importlib.util.spec_from_file_location(name, plugin / "__init__.py", submodule_search_locations=[str(plugin)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    store_module = sys.modules[f"{name}.store"]
    store = store_module.MemoryStore(db, migrate=True)
    store.close()
    version = re.search(r'^version = "([^"]+)"', (plugin / "pyproject.toml").read_text(encoding="utf-8"), re.M)
    return "hermes-plugin-holographic", version.group(1)


# The shadow tables FTS5 keeps for a virtual table <name>: an implementation detail of SQLite, not of the plugin.
_FTS5_SHADOWS = ("_data", "_idx", "_content", "_docsize", "_config")


def _sql(text) -> str | None:
    return " ".join(text.split()) if text else None


def snapshot(db: Path) -> dict:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        objects = conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master "
                               "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name").fetchall()
        tables, virtual, indexes, triggers = {}, {}, {}, {}
        fts5 = {o["name"] for o in objects if o["type"] == "table" and o["sql"]
                and o["sql"].upper().startswith("CREATE VIRTUAL TABLE") and "USING FTS5" in o["sql"].upper()}
        shadows = {v + suffix for v in fts5 for suffix in _FTS5_SHADOWS}
        for o in objects:
            if o["type"] == "table":
                if o["name"] in shadows:
                    continue
                if o["sql"] and o["sql"].upper().startswith("CREATE VIRTUAL TABLE"):
                    virtual[o["name"]] = _sql(o["sql"])
                    continue
                cols = conn.execute(f"PRAGMA table_info('{o['name']}')").fetchall()
                tables[o["name"]] = {"sql": _sql(o["sql"]),
                                     "columns": [{"name": c["name"], "type": c["type"], "notnull": bool(c["notnull"]),
                                                  "default": c["dflt_value"], "pk": c["pk"]} for c in cols]}
            elif o["type"] == "index":
                indexes[o["name"]] = {"table": o["tbl_name"], "sql": _sql(o["sql"])}
            elif o["type"] == "trigger":
                triggers[o["name"]] = {"table": o["tbl_name"], "sql": _sql(o["sql"])}
        meta = {}
        for r in conn.execute("SELECT key, value FROM meta ORDER BY key"):
            meta[r["key"]] = f"<{_MASK[r['key']]}>" if r["key"] in _MASK else r["value"]
        rows = {t: conn.execute(f"SELECT COUNT(*) FROM '{t}'").fetchone()[0] for t in tables}
        return {"tables": tables, "virtual_tables": virtual, "indexes": indexes, "triggers": triggers,
                "meta": meta, "rows": rows}
    finally:
        conn.close()


def main(argv: list[str]) -> int:
    side, out = argv[0], Path(argv[1])
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "memory_store.db"
        if side == "holomem":
            plugin, version = _open_holomem(db)
        elif side == "hermes":
            plugin, version = _open_hermes(db, Path(argv[2]), Path(argv[3]))
        else:
            raise SystemExit(f"unknown side {side!r}: holomem or hermes")
        data = {"plugin": plugin, "version": version, "made_by": "scripts/bridge_schema_snapshot.py",
                "sqlite": sqlite3.sqlite_version, **snapshot(db)}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=False) + "\n", encoding="utf-8", newline="\n")
    print(f"{plugin} {version}: {len(data['tables'])} tables -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
