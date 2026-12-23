"""What the word analysis (text.analyze) says of a fact, in the form recall reads it, and that form kept in the store.

Every prompt of a client that starts a process per hook (Codex) analysed the text of every fact again: more than half of
a cold recall, growing with the store (2026-12-23). The analysis is a function of the text and of this release's rules,
so the store keeps it beside the fact (fact_analyses, store.py). A row counts only when its digest says it was made by these
rules from this text and is whole; any other is made again. The words of a fact are in it, so it lives in the same file
and goes with the fact by the file's own triggers, whichever version deletes it; a text that looks like it holds a
secret is never kept."""
from __future__ import annotations

import hashlib
import json
import unicodedata
from functools import lru_cache
from pathlib import Path

from . import text as _text
from .text import analyze, content_stems, name_forms

_SETS = ("bag", "keys", "heads", "mods", "stems", "names")
_BY_LANG = ("roots", "lang_keys", "lemma_keys")  # {(language, key)}


class FactAnalysis:
    """A fact's text as recall compares it: what text.Term.match and gram_coverage read of an Analysis, under the same names,
    with the text's content_stems (*stems*) and the forms of its words read as names (*names*). *raw*, the JSON the rest is
    read from, is opened on the first question that needs it: a term none of whose keys is in it is not in the fact
    (may_hold), which is most facts for most words."""

    def __init__(self, folded: str, seamed: str, raw: str):
        self.text, self.seamed, self.raw = folded, seamed, raw

    @classmethod
    def of(cls, text: str) -> FactAnalysis:
        """*text* analysed now."""
        a = analyze(text)
        names = frozenset().union(*(name_forms(w.text) for w in a.words if not w.stop and not w.identifier))
        said = {name: sorted(getattr(a, name)) for name in ("bag", "keys", "heads", "mods")}
        said |= {"stems": sorted(content_stems(text)), "names": sorted(names)}
        for name in _BY_LANG:
            by_lang: dict[str, list] = {}
            for lang, key in sorted(getattr(a, name)):
                by_lang.setdefault(lang, []).append(key)
            said[name] = by_lang
        said |= {"german": a.german, "dutch": a.dutch,
                 "suffix_words": None if a.suffix_words is None else sorted(a.suffix_words)}
        return cls(a.text, a.seamed, json.dumps(said, ensure_ascii=False))

    def __getattr__(self, name: str):
        if name.startswith("_") or "raw" not in self.__dict__ or "bag" in self.__dict__:
            raise AttributeError(name)
        said = json.loads(self.raw)
        for key in _SETS:
            said[key] = frozenset(said[key])
        for key in _BY_LANG:
            said[key] = frozenset((lang, k) for lang, keys in said[key].items() for k in keys)
        if said["suffix_words"] is not None:
            said["suffix_words"] = frozenset(said["suffix_words"])
        self.__dict__.update(said)
        return getattr(self, name)

    def may_hold(self, probes) -> bool:
        """False only when none of *probes* (strings, as text.probes writes them) is in the fact in any of its fields."""
        return any(p in self.raw or p in self.text for p in probes)


@lru_cache(maxsize=1)
def _sources() -> bytes:
    """What an analysis depends on besides the text: the code, its word lists and libraries. The screens too: they decide
    what is kept, so a release that learns a new secret's shape makes every row again."""
    here = Path(__file__).parent
    h = hashlib.sha256(unicodedata.unidata_version.encode())
    for name in ("analyses.py", "text.py", "screen.py", "dictionaries/cjk_fold.py"):
        h.update((here / name).read_bytes().replace(b"\r\n", b"\n"))
    for part in sorted((here / "dictionaries").glob("*/*")):
        if part.suffix in (".tsv", ".txt"):  # the tables (text._read_table), not Python's __pycache__
            h.update(f"{part.parent.name}/{part.name}:{part.stat().st_size};".encode())
    if _text._STEMMERS:  # the library names no version of itself
        for part in sorted(Path(_text.snowballstemmer.__file__).parent.glob("*.py")):
            h.update(f"{part.name}:{part.stat().st_size};".encode())
        h.update(type(_text._STEMMERS["en"]).__module__.encode())  # its C build, when that is installed
    return h.digest()


# The switches of text.py: an experiment or a test turns one while the code stays the same
_SWITCHES = tuple(k for k, v in sorted(vars(_text).items()) if k.startswith("_") and k.isupper()
                  and (isinstance(v, bool) or k.endswith("_DERIVATION")))


def rules() -> bytes:
    """What a kept analysis must have been made by."""
    return _sources() + repr([getattr(_text, k) for k in _SWITCHES]).encode()


def secret(text: str) -> bool:
    """Whether *text* looks like it holds a secret: its words are not written a second time."""
    from .screen import _secret_in

    return _secret_in(text)


def digest(rules_: bytes, text: str, analysis: FactAnalysis) -> str:
    h = hashlib.sha256(rules_)
    for part in (text, analysis.text, analysis.seamed, analysis.raw):
        data = part.encode("utf-8", "surrogatepass")
        h.update(b"%d:" % len(data))
        h.update(data)
    return h.hexdigest()
