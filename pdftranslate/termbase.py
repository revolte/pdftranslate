"""Glossary and translation memory for `pdftranslate`.

Glossary: a CSV file of terms that must always be translated the same way.

    # source term, target term      (lines starting with # are comments)
    ashing,calcination
    analytical blank,blanc analytique
    ETHOS UP,ETHOS UP                (same on both sides = never translate)

By default `translate --from English --to French` loads
~/.config/pdftranslate/glossary/english-french.csv if it exists; --glossary adds more files.

Translation memory: every translated text, shared by all documents, in
~/.local/share/pdftranslate/memory.sqlite. Text seen before is reused without the model.
Corrections: export to CSV, fix the target column in a spreadsheet, import back.
Imported entries are marked as checked and are never overwritten by the model.

    pdftranslate memory stats
    pdftranslate memory export fixes.csv --from English --to French
    pdftranslate memory import fixes.csv
"""
import argparse
import csv
import os
import re
import shutil
import sqlite3
import sys
import time
import unicodedata

CONFIG = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "pdftranslate")
DATA = os.path.join(os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share")), "pdftranslate")
AUTO = "auto"
# before the split from modelfit (2026-12) these lived under "modelfit"
OLD_CONFIG = os.path.join(os.path.dirname(CONFIG), "modelfit")
OLD_DATA = os.path.join(os.path.dirname(DATA), "modelfit")


def migrate_old_data(font_cache=None):
    """Move the glossary, translation memory and font cache from modelfit's folders,
    once, when the new place is still empty. Returns the moved paths."""
    pairs = [(os.path.join(OLD_CONFIG, "glossary"), os.path.join(CONFIG, "glossary"))]
    pairs += [(os.path.join(OLD_DATA, "memory.sqlite" + x), os.path.join(DATA, "memory.sqlite" + x))
              for x in ("", "-wal", "-shm")]
    moved = []
    if font_cache:                      # a cache: merge file by file, the new copy wins
        old = os.path.join(os.path.dirname(os.path.dirname(font_cache)), "modelfit", "fonts")
        if os.path.isdir(old):
            os.makedirs(font_cache, exist_ok=True)
            for name in os.listdir(old):
                if not os.path.exists(os.path.join(font_cache, name)):
                    shutil.move(os.path.join(old, name), font_cache)
            shutil.rmtree(old, ignore_errors=True)
            moved.append(font_cache)
    for old, new in pairs:
        if os.path.isdir(new) and not os.listdir(new):
            os.rmdir(new)               # an empty folder (e.g. made by a test) counts as missing
        if os.path.exists(old) and not os.path.exists(new):
            os.makedirs(os.path.dirname(new), exist_ok=True)
            shutil.move(old, new)
            moved.append(new)
    return moved


def lang_key(name):
    """'English' -> 'english'; the 'let the model tell' default -> 'auto'."""
    name = (name or "").strip().lower()
    if not name or name.startswith("the source"):
        return AUTO
    return re.sub(r"[^a-z0-9]+", "-", fold(name)).strip("-")


def fold(text):
    """Lower case without accents, for tolerant comparisons."""
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


# ---------------------------------------------------------------- glossary --

def _term_regex(term, loose_endings):
    """Regex for a term: whole words, case/accent-insensitive (applied to folded text).
    With loose_endings each word may take a short ending (plural, gender: -s, -es, -e)."""
    words = re.findall(r"\w+|[^\w\s]", fold(term))
    parts = []
    for w in words:
        if loose_endings and w.isalpha() and len(w) > 3:
            parts.append(re.escape(w) + r"\w{0,2}")
        else:
            parts.append(re.escape(w))
    return re.compile(r"(?<!\w)" + r"\W{0,3}".join(parts) + r"(?!\w)")


# short linking words that may differ without changing the term ("de"/"des"/"d'", "à", "of")
SMALL = r"(?:\W+(?:\w{1,3}\W+){0,2}|\W{0,3})"


def _target_regex(term):
    """Looser regex for checking a translation: content words in order, any short linking
    words between them, short endings allowed (plural, gender)."""
    words = [w for w in re.findall(r"\w+", fold(term)) if len(w) > 3 or w.isdigit()]
    if not words:
        return _term_regex(term, True)
    parts = []
    for w in words:
        if w.isalpha():   # compare stems: plural/singular, gender endings
            stem = re.sub(r"(es|s|x|e)$", "", w) if len(w) > 4 else w
            parts.append(re.escape(stem) + r"\w{0,3}")
        else:
            parts.append(re.escape(w))
    return re.compile(r"(?<!\w)" + SMALL.join(parts) + r"(?!\w)")


class Glossary:
    def __init__(self, entries=()):
        self.entries = []          # (source, target, source regex, target regex)
        for src, dst in entries:
            self.add(src, dst)

    def add(self, src, dst):
        src, dst = src.strip(), dst.strip()
        if src and dst:
            self.entries = [e for e in self.entries if fold(e[0]) != fold(src)]
            self.entries.append((src, dst, _term_regex(src, True), _term_regex(dst, True)))
            self.entries.sort(key=lambda e: -len(e[0]))   # longest terms first

    def __len__(self):
        return len(self.entries)

    @classmethod
    def load(cls, paths):
        g = cls()
        for path in paths:
            with open(path, newline="", encoding="utf-8-sig") as f:
                sample = f.read(2048)
                f.seek(0)
                delim = "\t" if sample.count("\t") > sample.count(",") else (
                    ";" if sample.count(";") > sample.count(",") else ",")
                for row in csv.reader(f, delimiter=delim):
                    if len(row) < 2 or not row[0].strip() or row[0].lstrip().startswith("#"):
                        continue
                    g.add(row[0], row[1])
        return g

    def find(self, text):
        """Glossary entries whose source term occurs in text (longest match wins)."""
        folded, hits, taken = fold(text), [], []
        for src, dst, rs, _ in self.entries:
            for m in rs.finditer(folded):
                if not any(m.start() < b and a < m.end() for a, b in taken):
                    taken.append((m.start(), m.end()))
                    hits.append((src, dst))
                    break
        return hits

    def violations(self, source, translation):
        """[(source term, expected target)] that the translation does not use."""
        folded = fold(translation)
        return [(s, d) for s, d in self.find(source)
                if not _target_regex(d).search(folded)]

    def hint(self, texts):
        """Instruction listing the glossary terms that occur in these texts."""
        seen = {}
        for t in texts:
            for s, d in self.find(t):
                seen[s] = d
        if not seen:
            return ""
        lines = [f"- {s} => {d}" + ("  (keep as is)" if fold(s) == fold(d) else "")
                 for s, d in seen.items()]
        return ("Glossary - always translate these terms exactly like this:\n" + "\n".join(lines)
                + "\n\n")


def default_glossary_path(src, dst):
    return os.path.join(CONFIG, "glossary", f"{lang_key(src)}-{lang_key(dst)}.csv")


# ------------------------------------------------------- translation memory --

def normalize(text):
    return re.sub(r"\s+", " ", text).strip()


class Memory:
    """Translation memory: (source language, target language, source text) -> translation."""

    def __init__(self, path=None):
        self.path = path or os.path.join(DATA, "memory.sqlite")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.execute("""CREATE TABLE IF NOT EXISTS tm (
            src_lang TEXT, tgt_lang TEXT, source TEXT, target TEXT,
            origin TEXT, updated REAL, checked INTEGER DEFAULT 0,
            PRIMARY KEY (src_lang, tgt_lang, source))""")
        self.db.commit()

    def get(self, src_lang, tgt_lang, texts):
        """{text: (translation, checked)} for the texts already in memory."""
        out = {}
        for t in texts:
            row = self.db.execute(
                "SELECT target, checked FROM tm WHERE src_lang=? AND tgt_lang=? AND source=?",
                (lang_key(src_lang), lang_key(tgt_lang), normalize(t))).fetchone()
            if row:
                out[t] = (row[0], bool(row[1]))
        return out

    def put(self, src_lang, tgt_lang, source, target, origin="", checked=False):
        """Store a translation; a checked (human) entry is never replaced by a model one."""
        key = (lang_key(src_lang), lang_key(tgt_lang), normalize(source))
        if not checked:
            row = self.db.execute("SELECT checked FROM tm WHERE src_lang=? AND tgt_lang=? AND source=?",
                                  key).fetchone()
            if row and row[0]:
                return False
        self.db.execute("INSERT OR REPLACE INTO tm VALUES (?,?,?,?,?,?,?)",
                        key + (target, origin, time.time(), int(checked)))
        self.db.commit()
        return True

    def stats(self):
        return self.db.execute("""SELECT src_lang, tgt_lang, COUNT(*), SUM(checked)
                                  FROM tm GROUP BY src_lang, tgt_lang ORDER BY 3 DESC""").fetchall()

    def export_csv(self, path, src_lang=None, tgt_lang=None):
        q, args = "SELECT src_lang, tgt_lang, source, target, checked, origin FROM tm", []
        if src_lang:
            q += " WHERE src_lang=?" + (" AND tgt_lang=?" if tgt_lang else "")
            args = [lang_key(src_lang)] + ([lang_key(tgt_lang)] if tgt_lang else [])
        rows = self.db.execute(q + " ORDER BY origin, source", args).fetchall()
        with open(path, "w", newline="", encoding="utf-8-sig") as f:   # BOM: Excel opens UTF-8
            w = csv.writer(f)
            w.writerow(["from", "to", "source", "translation", "checked", "document"])
            w.writerows(rows)
        return len(rows)

    def import_csv(self, path):
        """Rows whose translation differs from memory (or are new) become checked entries."""
        n = 0
        with open(path, newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                src, tgt = row.get("source", ""), row.get("translation", "")
                if not src.strip() or not tgt.strip():
                    continue
                cur = self.get(row["from"], row["to"], [src]).get(src)
                if cur is None or cur[0] != tgt or str(row.get("checked", "0")).strip() in ("1", "yes", "x"):
                    self.put(row["from"], row["to"], src, tgt, origin=row.get("document", ""),
                             checked=True)
                    n += 1
        return n


# --------------------------------------------------------------------- cli --

def main(argv=None):
    ap = argparse.ArgumentParser(prog="pdftranslate memory",
                                 description="Look at and correct the translation memory.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("stats", help="entries per language pair")
    e = sub.add_parser("export", help="write the memory to a CSV file to review or correct")
    e.add_argument("csv")
    e.add_argument("--from", dest="src")
    e.add_argument("--to")
    i = sub.add_parser("import", help="read corrections back (they become checked entries)")
    i.add_argument("csv")
    a = ap.parse_args(argv)
    m = Memory()
    if a.cmd == "stats":
        rows = m.stats()
        if not rows:
            print(f"The translation memory is empty ({m.path}).")
        for src, tgt, n, checked in rows:
            print(f"  {src} -> {tgt}: {n} texts ({checked or 0} checked by you)")
    elif a.cmd == "export":
        n = m.export_csv(a.csv, a.src, a.to)
        print(f"Wrote {n} texts to {a.csv}. Fix the 'translation' column, then: "
              f"pdftranslate memory import {a.csv}")
    else:
        print(f"Imported {m.import_csv(a.csv)} corrected or new texts as checked.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
