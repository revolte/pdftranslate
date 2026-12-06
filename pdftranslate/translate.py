"""Translate a PDF with a local model and keep its layout.

    pdftranslate brochure.pdf --to English

Each paragraph's text is removed from the page (images, colours and lines stay)
and its translation is written into the same box, with the same size, colour,
weight and alignment, shrunk only when it would not fit.

Needs PyMuPDF (`pip install pymupdf`) and an OpenAI-compatible chat server:
llama-server (for example started by `dofit run`, the default) or Ollama (--server
http://127.0.0.1:11434 --model qwen3:8b).
"""
import argparse
import io
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from .providers import PROVIDERS, ProviderError, local_ok, make_backend
from .termbase import Glossary, Memory, default_glossary_path

try:
    import pymupdf
except ImportError:  # a clear message from main() instead of a traceback
    pymupdf = None

BULLETS = "•›‣▪▸►-–·◦■□➢✓"


def is_bullet(t):
    """A bullet mark: one of BULLETS, or a symbol-font glyph (Wingdings, Symbol...),
    which PDFs store in the Unicode private use area (a Wingdings check mark is
    U+F0FC). Such a glyph cannot be translated or shown in another font."""
    return t in BULLETS or (bool(t) and all("\ue000" <= c <= "\uf8ff" for c in t))
LETTERS = re.compile(r"[^\W\d_]{2,}")
SYSTEM_FONTS = {  # (condensed, serif, bold, italic) -> candidates
    "sans": ["LiberationSans", "DejaVuSans", "NotoSans"],
    "narrow": ["LiberationSansNarrow", "DejaVuSansCondensed"],
    "serif": ["LiberationSerif", "DejaVuSerif", "NotoSerif"],
}
RTL_LANGS = ("arab", "عرب", "hebr", "farsi", "persian", "urdu")


# ---------------------------------------------------------------- layout --

class Para:
    """One paragraph: consecutive lines of one block that share a style."""

    def __init__(self, line, span):
        self.lines = [line]
        self.span = span          # dominant span: font, size, colour
        self.rect = pymupdf.Rect(line["bbox"])
        self.translation = None
        self.frame = None         # (x0, x1) of a picture this text is centred under/over
        self.group = False        # one of several stacked lines sharing a left edge

    @property
    def text_rect(self):
        """The paragraph's box without a leading bullet, which stays where it is:
        the translation then wraps with the same hanging indent."""
        r = pymupdf.Rect(self.rect)
        first = self.lines[0]
        if text_x0(first) > first["bbox"][0] + 0.5:      # the first line has a bullet
            r.x0 = max(r.x0, text_x0(first))
        return r

    @property
    def text(self):
        out = ""
        for i, ln in enumerate(self.lines):
            spans = ln["spans"]
            if i == 0:   # drop a leading bullet
                spans = [sp for sp in spans if sp["bbox"][0] >= text_x0(ln) or sp["bbox"][2] > text_x0(ln) + 1]
            t = "".join(sp["text"] for sp in spans).strip()
            if out.endswith("-") and t[:1].islower():
                out = out[:-1] + t
            else:
                out = (out + " " + t).strip()
        return re.sub(r"\s+", " ", out)

    @property
    def translatable(self):
        """Letter-spaced words ("M E R C U R Y") are translated in headings only: small
        ones are nearly always part of a logo."""
        return needs_translation(self.text) or (
            self.span["size"] >= 12 and needs_translation(unspace(self.text)[0]))

    def boxes(self):
        """The paragraph's lines as one box per left edge: more than one when its first
        or last lines make room for a title or a picture."""
        runs = []
        for ln in self.lines:
            if runs and abs(runs[-1][0]["bbox"][0] - ln["bbox"][0]) < self.span["size"] * 0.5:
                runs[-1].append(ln)
            else:
                runs.append([ln])
        return [pymupdf.Rect(min(ln["bbox"][0] for ln in r), r[0]["bbox"][1],
                             max(ln["bbox"][2] for ln in r), r[-1]["bbox"][3]) for r in runs]

    @property
    def align(self):
        if self.frame:
            return "center"
        if len(self.lines) < 2 or "_card" in self.lines[0]:
            return "left"
        x0 = [text_x0(self.lines[0])] + [ln["bbox"][0] for ln in self.lines[1:]]
        x1 = [ln["bbox"][2] for ln in self.lines[:-1]]  # last line is short
        mid = [(a + ln["bbox"][2]) / 2 for a, ln in zip(x0, self.lines)]
        size = self.span["size"]
        if max(x0) - min(x0) < size * 0.3:
            return "justify" if len(x1) > 1 and max(x1) - min(x1) < size * 0.3 else "left"
        if max(mid) - min(mid) < size * 0.4:
            return "center"
        if max(ln["bbox"][2] for ln in self.lines) - min(ln["bbox"][2] for ln in self.lines) < size * 0.3:
            return "right"
        return "left"

    @property
    def line_height(self):
        if len(self.lines) < 2:
            return 1.15
        ys = [ln["spans"][0]["origin"][1] for ln in self.lines]
        gaps = [b - a for a, b in zip(ys, ys[1:]) if b > a]
        return max(0.9, min(2.0, (sum(gaps) / len(gaps)) / self.span["size"])) if gaps else 1.15


def dominant(line):
    return max(line["spans"], key=lambda s: len(s["text"].strip()) * s["size"])


def style(span):
    return (span["font"], round(span["size"]), span["color"])


def page_rules(page):
    """Thin horizontal lines drawn on the page (table and list rules)."""
    out = []
    for d in page.get_drawings():
        r = d["rect"]
        if r.height < 2 and r.width > 20:
            out.append(tuple(r))
    return out


def ruled_between(a, b, rules):
    """True when a rule runs between box a and the box b below it."""
    return any(a[3] - 1 <= (r[1] + r[3]) / 2 <= b[1] + 1 and _overlaps_x(r, a) and _overlaps_x(r, b)
               for r in rules)


def left_group(p, paras):
    """True when p is one of several stacked items that share a left edge (a
    left-aligned block of separate lines, as in a cover title)."""
    size = p.span["size"]
    for q in paras:
        if q is p or abs(q.rect.x0 - p.rect.x0) > 1:
            continue
        gap = max(q.rect.y0 - p.rect.y1, p.rect.y0 - q.rect.y1)
        if gap < max(size, q.span["size"]) and stacked(p.rect, q.rect):
            return True
    return False


def picture_frame(p, pictures):
    """(x0, x1) of a wider picture just above or below p whose centre every line of p
    shares: p is its caption, centred under it, and may use the picture's width.
    (Left/centre alignment cannot be told apart from the text alone when the lines
    are of about equal length.)"""
    size = p.span["size"]
    for pic in pictures:
        x0, y0, x1, y1 = pic
        near = (p.rect.y0 - size * 3 <= y1 <= p.rect.y0 + 1) or (p.rect.y1 - 1 <= y0 <= p.rect.y1 + size * 3)
        if not near or x1 - x0 < p.rect.width + size:
            continue
        mid = (x0 + x1) / 2
        if all(abs((text_x0(ln) + ln["bbox"][2]) / 2 - mid) < max(2, size * 0.25) for ln in p.lines):
            return (x0, x1)
    return None


def paragraphs(page):
    out = []
    rules = page_rules(page)
    pictures = [i["bbox"] for i in page.get_image_info()]
    blocks = join_split_lines([b for b in page.get_text("dict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)["blocks"]
                               if b["type"] == 0])
    edges = [(ln["bbox"][0], ln["bbox"][2]) for b in blocks for ln in b["lines"]]
    all_lines = [ln for b in blocks for ln in b["lines"]]
    text_right = max((ln["bbox"][2] for ln in all_lines), default=page.rect.x1)
    for ln in all_lines:
        # free space right of a table cell (a line with two or more other texts on its
        # row): up to the next cell, or to the margin for the last column. 0 otherwise
        # (captions beside a picture or a text column, ordinary paragraphs).
        x0, y0, x1, y1 = ln["bbox"]
        row = [o["bbox"] for o in all_lines if o is not ln
               and min(y1, o["bbox"][3]) - max(y0, o["bbox"][1]) > (y1 - y0) * 0.3]
        right = [o[0] for o in row if o[0] >= x1 - 1]
        left = [o for o in row if o[2] <= x0 + 1]
        cells = len(right) + len(left) >= 2       # a table row: two or more other cells
        ln["_free"] = ((min(right) - x1) if right else text_right - x1) if cells else 0

    marks = [sp["bbox"] for b in blocks for ln in b["lines"] for sp in ln["spans"]
             if sp["text"].strip() and is_bullet(sp["text"].strip())]
    for b in blocks:           # a bullet glyph just left of a line starts a new item
        for ln in b["lines"]:
            x0, y0, _, y1 = ln["bbox"]
            h = y1 - y0
            ln["_bullet"] = any(x0 - 3 * h < m[2] <= x0 + 1 and min(y1, m[3]) - max(y0, m[1]) > h * 0.3
                                for m in marks)

    skip_leading_spaces(page, all_lines)
    mark_justified(all_lines)
    mark_cards(all_lines, rules)

    def col_right(line):
        """Right edge of the text column `line` belongs to (lines sharing its left edge)."""
        if "_right" in line:
            return line["_right"]
        x0 = line["bbox"][0]
        return max([x1 for a, x1 in edges if abs(a - x0) < 3] + [line["bbox"][2]])

    for block in blocks:
        cur = None
        for line in block["lines"]:
            if not "".join(s["text"] for s in line["spans"]).strip():
                continue
            if abs(line["dir"][0] - 1) > 0.01:       # rotated text: leave it alone
                cur = None
                continue
            span = dominant(line)
            first = line["spans"][0]["text"].lstrip()[:1]
            if cur is not None:
                prev = cur.lines[-1]["bbox"]
                size = span["size"]
                new = (style(span) != style(cur.span)
                       or (first and is_bullet(first)) or line.get("_bullet")
                       or line["bbox"][1] - prev[3] > size * 0.6      # paragraph gap
                       or line["bbox"][1] < prev[3] - size * 0.5      # side by side
                       or not stacked(prev, line["bbox"])              # another table column
                       or ruled_between(prev, line["bbox"], rules)     # a list or table rule
                       or not continues(cur.lines[-1], line, col_right(cur.lines[-1])))
                if not new:
                    cur.lines.append(line)
                    cur.rect |= line["bbox"]
                    continue
            cur = Para(line, span)
            cur.col_right = col_right(line)
            out.append(cur)
    out = merge_blocks(out, rules)
    for p in out:
        p.group = left_group(p, out)
        p.frame = None if p.group else picture_frame(p, pictures)
    return out


def skip_leading_spaces(page, lines):
    """A heading can start with spaces that leave room for a drawn bar or icon: note
    where its first word really starts, so the translation starts there too."""
    words = None
    for ln in lines:
        span = next((s for s in ln["spans"] if s["text"].strip()), None)
        if span is None or not span["text"][0].isspace() or is_bullet(span["text"].strip()):
            continue
        words = page.get_text("words") if words is None else words
        x0, y0, x1, y1 = span["bbox"]
        starts = [w[0] for w in words if x0 - 0.5 <= w[0] < x1 and y0 - 1 <= (w[1] + w[3]) / 2 <= y1 + 1
                  and span["text"].split()[0].startswith(w[4][:1])]
        if starts:
            ln["_x0"] = min(starts)


def mark_justified(lines):
    """Give every line of a justified paragraph its real right edge (`_right`). Other text
    on the page that happens to start at the same x says nothing about its width."""
    chains = []
    for ln in sorted((ln for ln in lines if line_text(ln)), key=lambda ln: ln["bbox"][1]):
        size = dominant(ln)["size"]
        for c in chains:
            last = c[-1]
            if (style(dominant(last)) == style(dominant(ln)) and abs(last["bbox"][0] - ln["bbox"][0]) < 3
                    and -size * 0.3 < ln["bbox"][1] - last["bbox"][3] < size * 0.6):
                c.append(ln)
                break
        else:
            chains.append([ln])
    for c in chains:
        right = max(ln["bbox"][2] for ln in c)
        full = sum(ln["bbox"][2] > right - 1 for ln in c)
        wide = right - c[0]["bbox"][0] > 10 * dominant(c[0])["size"]     # not a table column
        if full >= 3 and full >= 0.6 * len(c) and wide:
            for ln in c:
                ln["_right"] = right


def mark_cards(lines, rules):
    """Product cards: three or more equal rules side by side, each with a short text right
    below. The rule shows how wide the text's column is (`_card`: its right edge)."""
    for r in rules:
        row = [q for q in rules if abs(q[1] - r[1]) < 2 and abs((q[2] - q[0]) - (r[2] - r[0])) < 2]
        if len(row) < 3:
            continue
        bottom = r[3]
        for ln in sorted(lines, key=lambda ln: ln["bbox"][1]):
            x0, y0, x1, y1 = ln["bbox"]
            if abs(x0 - r[0]) < 2 and x1 <= r[2] + 2 and -0.3 < (y0 - bottom) / (y1 - y0) < 0.6:
                ln["_card"] = r[2]
                bottom = y1


def join_split_lines(blocks):
    """Justified text has wide word gaps, and PDF extraction often cuts such a line
    into several pieces (even several blocks). Glue pieces back together when they
    share a baseline and font size and the gap is under about one character height."""
    lines = [(bi, ln) for bi, b in enumerate(blocks) for ln in b["lines"]
             if ln["spans"] and abs(ln["dir"][0] - 1) <= 0.01]
    lines.sort(key=lambda t: (round(t[1]["spans"][0]["origin"][1]), t[1]["bbox"][0]))
    gone = set()
    for i, (_, a) in enumerate(lines):
        if id(a) in gone:
            continue
        for _, b in lines[i + 1:]:
            if id(b) in gone:
                continue
            sa, sb = a["spans"][-1], b["spans"][0]
            if abs(sa["origin"][1] - sb["origin"][1]) > 0.5:
                break
            size = sa["size"]
            gap = b["bbox"][0] - a["bbox"][2]
            if abs(sa["size"] - sb["size"]) < 0.3 and -1 < gap < size * 1.2:
                if not sa["text"].endswith(" "):
                    sa["text"] += " "
                a["spans"] = a["spans"] + b["spans"]
                a["bbox"] = (a["bbox"][0], min(a["bbox"][1], b["bbox"][1]),
                             b["bbox"][2], max(a["bbox"][3], b["bbox"][3]))
                gone.add(id(b))
            elif gap >= size * 1.2:
                break
    _join_even_gaps([ln for _, ln in lines if id(ln) not in gone], gone)
    for b in blocks:
        b["lines"] = [ln for ln in b["lines"] if id(ln) not in gone]
    return [b for b in blocks if b["lines"]]


def _join_even_gaps(lines, gone):
    """A fully justified short line (PowerPoint: 'Powerful   software   for   results')
    can have word gaps of several character heights. Table cells are as far apart, but
    their gaps differ (text lengths vary, columns are fixed); justified gaps are all
    equal. Join three or more words on a baseline whose gaps agree within ~1 pt, when
    the next line of the paragraph starts just below at the same x (a justified line is
    never a paragraph's last; a row of labels under icons has nothing just below it)."""
    def glue(a, b):
        sa = a["spans"][-1]
        if not sa["text"].endswith(" "):
            sa["text"] += " "
        a["spans"] = a["spans"] + b["spans"]
        a["bbox"] = (a["bbox"][0], min(a["bbox"][1], b["bbox"][1]),
                     b["bbox"][2], max(a["bbox"][3], b["bbox"][3]))
        gone.add(id(b))

    i = 0
    while i < len(lines):
        run = [lines[i]]
        size = lines[i]["spans"][-1]["size"]
        for ln in lines[i + 1:]:
            prev = run[-1]
            sa, sb = prev["spans"][-1], ln["spans"][0]
            gap = ln["bbox"][0] - prev["bbox"][2]
            if (abs(sa["origin"][1] - sb["origin"][1]) > 0.5 or abs(sa["size"] - sb["size"]) > 0.3
                    or not 0 < gap < size * 4 or is_bullet(sb["text"].strip()[:1])
                    or len(line_text(ln)) < 2 or len(line_text(prev)) < 2):
                break
            if len(run) > 1 and abs(gap - (run[1]["bbox"][0] - run[0]["bbox"][2])) > max(1.0, size * 0.08):
                break
            run.append(ln)
        x = text_x0(run[0])
        below = any(-size * 0.3 <= ln["bbox"][1] - run[0]["bbox"][3] < size * 0.8
                    and abs(ln["bbox"][0] - x) < size * 0.5 for ln in lines)
        if len(run) >= 3 and below:
            for ln in run[1:]:
                glue(run[0], ln)
        i += len(run)


def stacked(a, b):
    """True when box b sits under box a (they overlap horizontally), as wrapped lines do;
    table cells of different columns do not."""
    overlap = min(a[2], b[2]) - max(a[0], b[0])
    return overlap > 0.5 * min(a[2] - a[0], b[2] - b[0])


def line_text(line):
    return "".join(s["text"] for s in line["spans"]).strip()


def continues(prev, line, col_right):
    """True when `line` is the wrapped rest of `prev`, not a new item."""
    a, b = line_text(prev), line_text(line)
    if not a or not b:
        return False
    if is_bullet(b[0]):
        return False
    if a[-1] in ".!?;" and not b[0].islower():
        # a sentence that ends exactly at the right edge of a justified paragraph
        right = prev.get("_right")
        return right is not None and right == line.get("_right") and prev["bbox"][2] > right - 1
    size = dominant(line)["size"]
    room = col_right - prev["bbox"][2]
    word = b.split()[0]
    word_w = (line["bbox"][2] - line["bbox"][0]) * len(word) / max(len(b), 1)
    if "_card" in prev and prev["_card"] == line.get("_card") \
            and word_w > prev["_card"] - prev["bbox"][2] - size * 0.8:
        return True           # in a product card, and the word would hardly have fitted
    if b[0].islower():
        # A wrapped line breaks only where the next word did not fit. After a line that
        # had room, a lowercase line is a new item when it repeats the first word (a list:
        # "for X" / "for Y") or is an address; otherwise a deliberate break in a title.
        if a[-1] in ",-–/(" or word_w + size * 1.5 > room:
            return True
        return not (word.lower() == a.split()[0].lower() or re.search(r"[@/]|\.\w", word))
    cell = prev.get("_free", 0) > size * 4 and not (a.isupper() and b.isupper())  # caps: a heading
    if (b[0].isupper() or b[0].isdigit()) and a[-1] not in ",-–/(" and (room > size * 1.5 or cell):
        return False          # capital after a line that was not full: a new item (or table cell)
    return word_w > room - size * 0.3


def text_x0(line):
    """Where the words of a line start, after any bullet or leading spaces."""
    if "_x0" in line:
        return line["_x0"]
    for s in line["spans"]:
        t = s["text"].strip()
        if t and not is_bullet(t):
            return s["bbox"][0]
    return line["bbox"][0]


def text_between(a, b, o):
    """True when line o runs between line a and line b below it (a title in mixed sizes)."""
    mid = [(r[1] + r[3]) / 2 for r in (a, o, b)]
    return mid[0] + 1 < mid[1] < mid[2] - 1 and _overlaps_x(a, o) and _overlaps_x(b, o)


def merge_blocks(paras, rules=()):
    """Many PDFs store every line as its own block: join a block to the one just
    above it when the style matches and the left edges (or centres) line up."""
    out = []
    for q in paras:
        first = "".join(s["text"] for s in q.lines[0]["spans"]).lstrip()[:1]
        size = q.span["size"]
        target = None
        if not is_bullet(first) and not q.lines[0].get("_bullet"):
            for p in reversed(out[-12:]):
                last = p.lines[-1]["bbox"]
                gap = q.rect.y0 - last[3]
                if style(p.span) != style(q.span) or not (-size * 0.3 < gap < size * 0.65):
                    continue
                if ruled_between(last, q.lines[0]["bbox"], rules):
                    continue
                if any(text_between(last, q.lines[0]["bbox"], ln["bbox"])
                       for o in paras if o is not p and o is not q for ln in o.lines):
                    continue
                left = abs(q.rect.x0 - text_x0(p.lines[-1])) < size * 0.5
                centred = abs((q.rect.x0 + q.rect.x1) - (last[0] + last[2])) < size
                if (left or centred) and continues(
                        p.lines[-1], q.lines[0], p.lines[-1].get("_right") or max(p.rect.x1, q.rect.x1, p.col_right)):
                    target = p
                    break
        if target:
            target.lines += q.lines
            target.rect |= q.rect
        else:
            out.append(q)
    return out


def needs_translation(text):
    return bool(LETTERS.search(text))


# ----------------------------------------------------------------- model --

def parse_json(text):
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b < a:
        return {}
    try:
        return json.loads(text[a:b + 1])
    except json.JSONDecodeError:
        return {}


def system_prompt(src, dst, context):
    return (
        f"You are a scientific and technical translator and a native writer of {dst}. Translate "
        f"every value of the JSON object from {src} into {dst}. The texts are pieces of one document"
        + (f" ({context})" if context else "") +
        ". Translate the ideas, not the words: understand what each text means, then write it as a "
        f"specialist of the field would write it directly in {dst}. Change the word order, the "
        "grammar and the sentence structure freely, and replace idioms, slogans and figures of "
        "speech by what is natural to say; never copy the phrasing of the original. "
        "Stay exact about the science: keep every fact, number, condition and degree of certainty, "
        "and add no claim. Rules: keep product names, model numbers, brand names, trademarks, "
        "chemical formulas, numbers and units as written (only adapt the decimal separator to "
        f"{dst} usage); keep bullets and "
        "punctuation marks at the start of a text; use the usual technical terms of the "
        "field; be as concise as the original because the translation must fit in the "
        "same space; the texts are in reading order and neighbouring texts can be parts of one "
        "heading or sentence split over several lines (for example 'WE HELP' then 'CHEMISTS'): "
        "translate each part so that together they read as one correct phrase, and never move "
        "words from one key to another; if a text needs no translation, return it unchanged. "
        "Reply with only the JSON object, same keys, no comments.")


SPACED = re.compile(r"(?<!\S)(?:[^\W\d_] ){3,}[^\W\d_](?!\S)")


def unspace(text):
    """'MILESTONE C O N N E C T' -> ('MILESTONE CONNECT', ['CONNECT']): models garble
    letter-spaced words, so send them as plain words and space them out again after."""
    words = []

    def join(m):
        words.append(m.group(0).replace(" ", ""))
        return words[-1]
    return SPACED.sub(join, text), words


def respace(text, words):
    for w in words:
        text = re.sub(rf"\b{re.escape(w)}\b", " ".join(w), text, count=1)
    return text


def respace_all(text, word):
    """Space out the translation of a letter-spaced heading when it is about as long."""
    text = text.strip()
    return " ".join(text) if " " not in text and len(text) <= len(word) + 1 else text


def translate_batch(texts, args, context, strict=True, glossary=None):
    """texts: list of str -> list of translations (None when the model failed).
    Glossary terms found in the texts are listed in the user message, not the system
    prompt, so the system prompt stays identical and the server can reuse its cache."""
    plain = [unspace(t) for t in texts]
    payload = {str(i + 1): t for i, (t, _) in enumerate(plain)}
    hint = glossary.hint([t for t, _ in plain]) if glossary else ""
    messages = [{"role": "system", "content": system_prompt(args.src, args.to, context)},
                {"role": "user", "content": hint + json.dumps(payload, ensure_ascii=False)}]
    got = parse_json(args.backend.chat(messages, think=getattr(args, "think", False)))
    out = []
    for i, (src, words) in enumerate(plain):
        t = got.get(str(i + 1))
        others = {o for j, (o, _) in enumerate(plain) if j != i}
        if strict:   # in a batch, answers can slip to the wrong key
            ok = isinstance(t, str) and plausible(src, t) and (t.strip() not in others or t.strip() == src)
        else:
            ok = isinstance(t, str) and bool(t.strip())
        if not ok:
            out.append(None)                            # retried on its own
        elif SPACED.fullmatch(texts[i].strip()):
            out.append(respace_all(t, words[0]))
        else:
            out.append(respace(t, words))
    return out


def plausible(src, dst):
    """Catch answers that went to the wrong key: empty, or far too long/short."""
    a, b = len(src.strip()), len(dst.strip())
    if b == 0:
        return False
    if a < 20:
        return b <= a * 2.2 + 12
    return 0.35 <= b / a <= 3.0


def batches(texts, limit):
    cur, size = [], 0
    for t in texts:
        if cur and size + len(t) > limit:
            yield cur
            cur, size = [], 0
        cur.append(t)
        size += len(t)
    if cur:
        yield cur


# ----------------------------------------------------------------- fonts --

def can_write(buf, ext, font):
    """False for an embedded font that MuPDF can show but refuses to write new text with
    (its maker marked it "do not embed", for example): found out here, not halfway through a page."""
    char = next((chr(c) for c in font.valid_codepoints() if chr(c).isalnum()), None)
    if char is None:
        return False
    try:
        pymupdf.open().new_page().insert_htmlbox(
            (10, 10, 200, 100), f"<p>{char}</p>", archive=pymupdf.Archive(buf, f"probe.{ext}"),
            css=f"@font-face {{font-family: probe; src: url(probe.{ext});}} p {{font-family: probe;}}")
        return True
    except Exception:
        return False


class Fonts:
    """Pick the font that draws a translation: the PDF's own font when it holds
    every character needed, else the closest system font."""

    def __init__(self, doc, rtl):
        self.doc, self.rtl = doc, rtl
        self.archive = pymupdf.Archive()
        self.faces = {}       # css family -> @font-face rule
        self.embedded = {}    # (page fonts) basefont -> (family, Font) or None
        self.system = {}

    def _add(self, family, filename, buffer):
        if family not in self.faces:
            self.archive.add(buffer, filename)
            self.faces[family] = f"@font-face {{font-family: {family}; src: url({filename});}}"
        return family

    def load_page(self, page):
        for xref, ext, _typ, base, _name, _enc in page.get_fonts():
            key = base.split("+")[-1]
            if key in self.embedded or ext in ("n/a", ""):
                continue
            try:
                _n, ext, _t, buf = self.doc.extract_font(xref)
                font = pymupdf.Font(fontbuffer=buf) if buf else None
            except Exception:
                font = None
            if font and not can_write(buf, ext, font):
                font = None              # a similar font is used instead
            self.embedded[key] = (f"emb{xref}", f"emb{xref}.{ext}", buf, font) if font else None

    def _system(self, fontname, bold, italic):
        n = fontname.lower()
        kind = ("serif" if re.search(r"serif(?!.*sans)|times|garamond|minion|georgia|cambria", n)
                and "sans" not in n else
                "narrow" if re.search(r"cn\b|cond|narrow|-?cn[o]?$|compressed", n) else "sans")
        suffix = {(False, False): "Regular", (True, False): "Bold",
                  (False, True): "Italic", (True, True): "BoldItalic"}[(bold, italic)]
        if self.rtl:
            kind, candidates = "arabic", [f"NotoNaskhArabic-{'Bold' if bold else 'Regular'}",
                                         f"NotoSansArabic-{'Bold' if bold else 'Regular'}"]
        else:
            candidates = [f"{c}-{suffix}" for c in SYSTEM_FONTS[kind]] + \
                         [c if suffix == "Regular" else f"{c}-{suffix}" for c in SYSTEM_FONTS[kind]]
        for c in candidates:
            path = find_font_file(c)
            if path:
                fam = re.sub(r"\W", "", c)
                with open(path, "rb") as f:
                    return self._add(fam, os.path.basename(path), f.read())
        return "sans-serif"

    def family(self, span, text):
        name = span["font"]
        st = font_style(name, span["flags"])
        emb = self.embedded.get(name)
        if emb and not self.rtl:
            fam, filename, buf, font = emb
            if covers(font, text):
                return self._add(fam, filename, buf), False, False   # the original font
        web = web_font(st, text) if not self.rtl else None
        if web:
            fam, path = web
            with open(path, "rb") as f:
                return self._add(fam, os.path.basename(path), f.read()), False, False
        bold, italic = st["weight"] >= 600, st["italic"]
        key = (name, bold, italic)
        if key not in self.system:
            self.system[key] = self._system(name, bold, italic)
        return self.system[key], bold, italic

    @property
    def css(self):
        return "\n".join(self.faces.values())


WEIGHTS = [("extralight", 200), ("ultralight", 200), ("hairline", 100), ("thin", 100),
           ("semibold", 600), ("demibold", 600), ("extrabold", 800), ("ultrabold", 800),
           ("light", 300), ("book", 400), ("regular", 400), ("roman", 400), ("medium", 500),
           ("demi", 600), ("bold", 700), ("heavy", 800), ("black", 900),
           ("lt", 300), ("md", 500), ("bd", 700), ("blk", 900)]
FONT_CACHE = os.path.join(os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
                          "pdftranslate", "fonts")
FONT_API = "https://api.fontsource.org/v1/fonts/"
METRIC_TWINS = {"arial": "arimo", "helvetica": "arimo", "times-new-roman": "tinos", "times": "tinos",
                "courier-new": "cousine", "courier": "cousine", "calibri": "carlito", "cambria": "caladea"}
SUBSETS = ["latin", "latin-ext", "cyrillic", "cyrillic-ext", "greek", "greek-ext", "vietnamese"]


def font_style(name, flags=0):
    """'ABCDEF+RobotoCondensed-LightItalic' -> family words, weight, italic, width."""
    base = name.split("+")[-1]
    parts = re.split(r"[-,]", base, maxsplit=1)
    fam, sty = parts[0], (parts[1] if len(parts) > 1 else "")
    if not sty:   # 'ArialBold', 'TimesNewRomanPSMT'
        m = re.search(r"(Bold|Italic|Light|Medium|Black|Oblique|Semibold).*$", fam)
        if m:
            fam, sty = fam[:m.start()], m.group(0)
    low = sty.lower()
    weight = next((w for k, w in WEIGHTS if k in low), 700 if flags & 16 else 400)
    italic = bool(flags & 2) or bool(re.search(r"italic|oblique|\bit$|(?:cn|lt|md|bd|th|rg)o$|ital", low))
    condensed = "cn" in low or bool(re.search(r"cond|narrow|compressed", low + " " + fam.lower()))
    fam = re.sub(r"(LTStd|LTPro|Std|Pro|PSMT|MT|PS|OT|LT)$", "", fam)
    slug = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", fam).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug).strip("-")      # 'Arial Nova' -> 'arial-nova'
    if condensed and "condensed" in low and "condensed" not in slug:
        slug += "-condensed"
    serif = bool(re.search(r"serif(?!.*sans)|times|garamond|minion|georgia|cambria|caslon|baskerville|bodoni|palatino", fam.lower())) \
        and "sans" not in fam.lower()
    return {"slug": slug, "weight": weight, "italic": italic, "condensed": condensed, "serif": serif}


def covers(font, text):
    return all(ch.isspace() or font.has_glyph(ord(ch)) for ch in text)


_API = {}


def _req(url):
    return urllib.request.Request(url, headers={"User-Agent": "pdftranslate"})


def _get(url, path):
    if os.path.exists(path):
        return path
    try:
        with urllib.request.urlopen(_req(url), timeout=15) as r:
            data = r.read()
    except (urllib.error.URLError, OSError, ValueError):
        return None
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


def font_info(slug):
    """Fontsource metadata for one family, cached on disk (None = not a free font)."""
    if slug not in _API:
        meta = os.path.join(FONT_CACHE, slug + ".json")
        if not os.path.exists(meta):
            try:
                with urllib.request.urlopen(_req(FONT_API + slug), timeout=15) as r:
                    data = r.read()
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    _API[slug] = None
                    return None
                data = b"null"         # not on Fontsource: remember that
            except (urllib.error.URLError, OSError, ValueError):
                _API[slug] = None      # offline (or a name no URL can hold): try again next run
                return None
            os.makedirs(FONT_CACHE, exist_ok=True)
            with open(meta, "wb") as f:
                f.write(data)
        with open(meta, "rb") as f:
            _API[slug] = json.load(f)
    return _API[slug]


def web_font(st, text):
    """Download the same free font (or the closest free one) from Fontsource.
    Only the font's family name is sent, never the document."""
    alias = METRIC_TWINS.get(st["slug"].replace("-neue", ""))
    substitute = (alias if alias and not st["condensed"] else "noto-serif" if st["serif"] else
                  "roboto-condensed" if st["condensed"] else "roboto")
    for slug in dict.fromkeys([st["slug"], substitute]):
        info = font_info(slug) if slug else None
        if not info or not info.get("variants"):
            continue
        w = min(info["variants"], key=lambda k: abs(int(k) - st["weight"]))
        styles = info["variants"][w]
        style = "italic" if st["italic"] and "italic" in styles else "normal"
        for sub in SUBSETS:
            url = styles[style].get(sub, {}).get("url", {}).get("ttf")
            if not url:
                continue
            path = _get(url, os.path.join(FONT_CACHE, f"{slug}-{sub}-{w}-{style}.ttf"))
            if path:
                try:
                    if covers(pymupdf.Font(fontfile=path), text):
                        return re.sub(r"\W", "", f"{slug}{sub}{w}{style}"), path
                except Exception:
                    pass
    return None


_FONT_INDEX = None


def find_font_file(stem):
    global _FONT_INDEX
    if _FONT_INDEX is None:
        _FONT_INDEX = {}
        for root in ("/usr/share/fonts", "/usr/local/share/fonts", os.path.expanduser("~/.local/share/fonts"),
                     os.path.expanduser("~/.fonts"), "/Library/Fonts", "/System/Library/Fonts",
                     os.path.expanduser("~/Library/Fonts"),
                     os.path.join(os.environ.get("WINDIR", "C:/Windows"), "Fonts"),
                     os.path.join(os.environ.get("LOCALAPPDATA", "~"), "Microsoft/Windows/Fonts")):
            for d, _, files in os.walk(root):
                for f in files:
                    if f.lower().endswith((".ttf", ".otf")):
                        _FONT_INDEX.setdefault(os.path.splitext(f)[0].lower(), os.path.join(d, f))
    return _FONT_INDEX.get(stem.lower())


# ----------------------------------------------------------------- write --

def hex_color(c):
    return f"#{c:06x}"


def _overlaps_x(a, b):
    return min(a[2], b[2]) - max(a[0], b[0]) > 0.5


def erase_rect(line, x0, keep):
    """The line's box trimmed so it does not touch any line in `keep`
    (redaction deletes every glyph whose box it touches)."""
    r = pymupdf.Rect(max(line["bbox"][0], x0), *line["bbox"][1:])
    mid = (r.y0 + r.y1) / 2
    for k in keep:
        if not _overlaps_x(r, k) or k[3] <= r.y0 or k[1] >= r.y1:
            continue
        if (k[1] + k[3]) / 2 < mid:
            r.y0 = max(r.y0, k[3] + 0.1)
        else:
            r.y1 = min(r.y1, k[1] - 0.1)
    if r.y1 - r.y0 < 1:            # fully overlapped: fall back to the middle band
        r.y0, r.y1 = mid - 0.5, mid + 0.5
    return r


def backgrounds(page):
    """Filled shapes (coloured panels and bands) that text may sit on."""
    return [tuple(d["rect"]) for d in page.get_drawings()
            if d.get("fill") is not None and d["rect"].width > 20 and d["rect"].height > 20]


def panel_bottom(rect, panels, page):
    """Bottom of the smallest coloured panel holding rect (text must not grow out of
    it: white text below a blue band would vanish), else the page bottom margin."""
    holding = [b for b in panels if b[0] <= rect.x0 + 1 and b[2] >= rect.x1 - 1
               and b[1] <= rect.y0 + 1 and b[3] >= rect.y1 - 1]
    if holding:
        return min(holding, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))[3]
    return page.rect.y1 - 15


def drawn_edges(rect, drawings):
    """x of every vertical edge drawn beside rect: a table's line, a panel, a frame."""
    edges = []
    for d in drawings:
        for item in d["items"]:
            if item[0] == "l":
                a, b = item[1], item[2]
                box = (min(a.x, b.x), min(a.y, b.y), max(a.x, b.x), max(a.y, b.y))
            elif item[0] == "re":
                box = tuple(item[1])
            else:
                box = tuple(d["rect"])
            if min(box[3], rect.y1) - max(box[1], rect.y0) > 2:
                edges += [box[0], box[2]]
    return edges


def room_right(rect, obstacles, drawings, limit):
    """How far a box can grow to the right, up to `limit`, before it reaches text, a
    picture, or the edge of a drawn shape."""
    edges = [o[0] for o in obstacles if min(o[3], rect.y1) - max(o[1], rect.y0) > 1]
    edges += drawn_edges(rect, drawings)
    return max(rect.x1, min([limit] + [x - 2 for x in edges if x >= rect.x1 - 0.5]))


def room_below(rect, others, limit):
    """How far a box can grow downward before it reaches another text line."""
    y = rect.y1 + limit
    mid = (rect.y0 + rect.y1) / 2
    for o in others:
        if _overlaps_x(rect, o) and o[1] > mid:     # a line below (or reaching into the box)
            y = min(y, o[1] - 0.5)
    return max(rect.y1, y)


def insert_flow(page, boxes, html, css, archive, size):
    """Write html through several boxes, one after the other, shrinking only as needed.
    Returns False when it does not fit at a readable size."""
    for scale in (1, 0.95, 0.9, MIN_SCALE, 0.8, 0.75, 0.7):
        story = pymupdf.Story(html, user_css=css + f" p {{font-size:{size * scale:.2f}px;}}", archive=archive)
        buf = io.BytesIO()
        writer = pymupdf.DocumentWriter(buf)
        dev = writer.begin_page(page.rect)
        more = 1
        for box in boxes:
            more, _ = story.place(box)
            story.draw(dev)
            if not more:
                break
        writer.end_page()
        writer.close()
        if not more:
            page.show_pdf_page(page.rect, pymupdf.open("pdf", buf.getvalue()), 0)
            return True
    return False


MIN_SCALE = 0.85   # a one-line item is shrunk at most this much before it may wrap


def rewrite_page(page, paras, fonts):
    todo = [p for p in paras if p.translation and p.translation.strip() != p.text]
    if not todo:
        return 0
    ids = {id(p) for p in todo}
    pictures = [i["bbox"] for i in page.get_image_info()]
    rules = page_rules(page)
    panels = backgrounds(page)
    drawings = page.get_drawings()
    text_right = max(ln["bbox"][2] for p in paras for ln in p.lines)
    keep = [ln["bbox"] for p in paras if id(p) not in ids for ln in p.lines]
    for p in todo:
        for i, ln in enumerate(p.lines):
            x0 = text_x0(ln) if i == 0 else ln["bbox"][0]
            page.add_redact_annot(erase_rect(ln, x0, keep), fill=False, cross_out=False)
    page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                          graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                          text=pymupdf.PDF_REDACT_TEXT_REMOVE)
    for p in todo:
        s = p.span
        fam, bold, italic = fonts.family(s, p.translation)
        align = "right" if fonts.rtl and p.align == "left" else p.align
        css = (fonts.css + "\n"
               f"body {{margin:0; padding:0;}} p {{margin:0; padding:0; font-family:{fam}; font-size:{s['size']:.2f}px;"
               f" color:{hex_color(s['color'])}; line-height:{p.line_height:.2f};"
               f" font-weight:{'bold' if bold else 'normal'}; font-style:{'italic' if italic else 'normal'};"
               f" text-align:{align};{' direction:rtl;' if fonts.rtl else ''}}}")
        # French puts a space before these marks: a line must not start with one
        text = re.sub(r"(?<=\S) (?=[:;!?%»](?:\s|$))", "\u00a0", p.translation)
        html = "<p>" + (text.replace("&", "&amp;").replace("<", "&lt;")
                        .replace(">", "&gt;").replace("\n", "<br>")) + "</p>"
        r = p.text_rect
        others = [ln["bbox"] for q in paras if q is not p for ln in q.lines]
        r.y1 = room_below(r, others, s["size"] * 0.35)   # room for descenders
        boxes = p.boxes()
        if len(boxes) == 2 and not fonts.rtl and any(
                pymupdf.Rect(o).intersects(r) and not any(b.intersects(o) for b in boxes) for o in others):
            # The paragraph wraps around a title: fill its boxes, not their outline.
            boxes[0].y1 = boxes[1].y0
            boxes[1].y1 = r.y1
            flow = css + " p {text-align:" + ("justify" if "_right" in p.lines[0] else "left") + ";}"
            if insert_flow(page, boxes, html, flow, fonts.archive, s["size"]):
                continue
        if len(p.lines) > 1 and align == "left" and "_card" in p.lines[0]:
            r.x1 = max(r.x1, p.lines[0]["_card"])
        if len(p.lines) > 1 and p.line_height < 1.15 and any(
                c.isupper() and unicodedata.decomposition(c) for c in p.translation):
            # Tight lines: the accent of a capital in the first line would stick out of
            # the box and be cut off, so start the box higher and the text where it was.
            pad = s["size"] * 0.2
            r.y0 -= pad
            css += f" p {{padding-top:{pad:.2f}px;}}"
        one_line = len(p.lines) == 1 and r.height < s["size"] * p.line_height * 1.9
        if len(p.lines) == 1 and align == "left":
            # A longer translation may use the rest of its text column (or table cell),
            # but never runs into text or a picture on the right.
            ln = p.lines[0]
            right = min(page.rect.x1 - 15,
                        max(r.x1 + min(s["size"] * 2, 30), getattr(p, "col_right", r.x1),
                            ln["bbox"][2] + ln.get("_free", 0) - 2))
            for o in others + pictures:
                if o[0] >= r.x1 - 0.5 and min(o[3], r.y1) - max(o[1], r.y0) > 1:
                    right = min(right, o[0] - 2)
            r.x1 = room_right(r, others + pictures, drawings, right)
        elif align == "center":
            # Centred text may widen equally on both sides: across its picture for a
            # caption, a little otherwise; never into other text or pictures.
            mid = (r.x0 + r.x1) / 2
            half = (p.frame[1] - p.frame[0]) / 2 - 2 if p.frame else r.width / 2 + min(s["size"] * 2, 30)
            for o in others + pictures:
                if min(o[3], r.y1) - max(o[1], r.y0) > 1 and not _overlaps_x(o, r):
                    half = min(half, abs((o[0] if o[0] >= r.x1 else o[2]) - mid) - 2)
            for x in drawn_edges(r, drawings):           # e.g. the frame around a label
                if x <= r.x0 + 0.5 or x >= r.x1 - 0.5:
                    half = min(half, abs(x - mid) - 2)
            half = min(half, mid - page.rect.x0 - 10, page.rect.x1 - 10 - mid)
            if half > r.width / 2:
                r.x0, r.x1 = mid - half, mid + half
        if one_line:
            # One line stays one line if that needs little shrinking; otherwise it may
            # wrap onto the free space below; only as a last resort is it shrunk further.
            nowrap = css + " p {white-space:nowrap;}"
            if page.insert_htmlbox(r, html, css=nowrap, archive=fonts.archive,
                                   scale_low=MIN_SCALE)[0] >= 0:
                continue
            tall = pymupdf.Rect(r.x0, r.y0, r.x1, min(
                room_below(r, others + pictures + rules, s["size"] * p.line_height * 1.35),
                panel_bottom(p.rect, panels, page)))
            if tall.height > r.height + s["size"] * 0.5 and page.insert_htmlbox(
                    tall, html, css=css, archive=fonts.archive, scale_low=MIN_SCALE)[0] >= 0:
                continue
            css = nowrap
            if align == "left":
                # No room to wrap: use the free space on the right, up to the page's
                # text margin, rather than shrink to an unreadable size.
                r.x1 = room_right(r, others + pictures, drawings, text_right)
        elif page.insert_htmlbox(r, html, css=css, archive=fonts.archive,
                                 scale_low=MIN_SCALE)[0] >= 0:
            continue
        else:
            # Too long for its box even shrunk a little: take one more line of free
            # space below (not over text, pictures or rules) before shrinking further.
            tall = pymupdf.Rect(r.x0, r.y0, r.x1, min(
                room_below(r, others + pictures + rules, s["size"] * p.line_height * 1.35),
                panel_bottom(p.rect, panels, page)))
            if tall.height > r.height + s["size"] * 0.5 and page.insert_htmlbox(
                    tall, html, css=css, archive=fonts.archive, scale_low=MIN_SCALE)[0] >= 0:
                continue
            if align == "left":
                r = tall
                r.x1 = room_right(r, others + pictures, drawings, text_right)
        page.insert_htmlbox(r, html, css=css, archive=fonts.archive, scale_low=0)
    return len(todo)


# ------------------------------------------------------------------ main --

def parse_pages(spec, n):
    if not spec:
        return list(range(n))
    pages = set()
    for part in spec.split(","):
        a, _, b = part.partition("-")
        pages.update(range(int(a) - 1, int(b or a)))
    return sorted(p for p in pages if 0 <= p < n)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pdftranslate", description=__doc__.split("\n\n")[0])
    ap.add_argument("pdf")
    ap.add_argument("--to", required=True, help="target language, e.g. English, French, Arabic")
    ap.add_argument("--from", dest="src", default="the source language",
                    help="source language (default: let the model tell)")
    ap.add_argument("-o", "--output", help="output PDF (default: <name>_<LANG>.pdf)")
    ap.add_argument("--pages", help="only these pages, e.g. 1-3,5")
    ap.add_argument("--provider", choices=["local"] + list(PROVIDERS), default="local",
                    help="local (default: your own model server, nothing leaves the PC), or an "
                         "online service with a free key: gemini (GEMINI_API_KEY) or "
                         "openrouter (OPENROUTER_API_KEY). Online, the text is sent to it.")
    ap.add_argument("--server", default="http://127.0.0.1:8080",
                    help="local OpenAI-compatible server (llama-server, or Ollama at :11434)")
    ap.add_argument("--model", help="model name (needed for Ollama; online: chosen automatically)")
    ap.add_argument("--context", default="", help="what the document is about, helps terminology")
    ap.add_argument("--think", action="store_true",
                    help="let hybrid models think before answering (slower)")
    ap.add_argument("--batch-chars", type=int,
                    help="source characters per request (default 2500 local, 6000 online: "
                         "fewer requests for free daily quotas)")
    ap.add_argument("--parallel", type=int, default=1,
                    help="requests sent at once (start the server with as many slots: -np N)")
    ap.add_argument("--glossary", action="append", default=[], metavar="CSV",
                    help="terms that must be translated a fixed way (repeatable; also loads "
                         "~/.config/pdftranslate/glossary/<from>-<to>.csv when it exists)")
    ap.add_argument("--no-memory", action="store_true",
                    help="do not use or fill the shared translation memory")
    ap.add_argument("--refresh", action="store_true",
                    help="translate again even if the memory already has a translation "
                         "(your own corrections are kept)")
    a = ap.parse_args(argv)

    if pymupdf is None:
        print("pdftranslate needs PyMuPDF:  pip install pymupdf", file=sys.stderr)
        return 1
    try:
        a.backend = make_backend(a.provider, a.server, a.model)
    except ProviderError as e:
        print(e, file=sys.stderr)
        return 1
    if a.batch_chars is None:
        a.batch_chars = 2500 if a.backend.local else 6000
    if not a.backend.local:
        print(f"translating online with {a.backend.label}: the document's text is sent to "
              f"{PROVIDERS[a.provider]['name']} (free tiers may use it to improve their models)")
    base, _ = os.path.splitext(a.pdf)
    out = a.output or f"{base}_{a.to[:2].upper()}.pdf"
    paths = [p for p in [default_glossary_path(a.src, a.to)] if os.path.exists(p)]
    for p in a.glossary:
        if not os.path.exists(p):
            print(f"glossary not found: {p}", file=sys.stderr)
            return 1
        paths.append(p)
    glossary = Glossary.load(paths)
    if len(glossary):
        print(f"glossary: {len(glossary)} terms from {', '.join(paths)}")
    memory = None if a.no_memory else Memory()
    cache_path = out + ".cache.json"     # only used with --no-memory (resume support)
    cache = json.load(open(cache_path, encoding="utf-8")) if a.no_memory and os.path.exists(cache_path) else {}
    checked = set()                      # texts whose translation a person checked

    doc = pymupdf.open(a.pdf)
    rtl = any(k in a.to.lower() for k in RTL_LANGS)
    fonts = Fonts(doc, rtl)
    pages = parse_pages(a.pages, doc.page_count)
    t0 = time.time()

    # 1. read every page: paragraphs in reading order
    layout, todo = {}, []
    for pno in pages:
        page = doc[pno]
        paras = paragraphs(page)
        if not paras:
            print(f"page {pno + 1}: no text layer (scanned page?), kept as is")
            continue
        layout[pno] = paras
        col = page.rect.width / 3   # reading order: by column, then top to bottom
        todo += [p.text for p in sorted(paras, key=lambda p: (int(p.rect.x0 // col), p.rect.y0, p.rect.x0))
                 if p.translatable]
    todo = list(dict.fromkeys(todo))     # each text once per document
    reused = 0
    if memory:
        for t, (g, ok) in memory.get(a.src, a.to, todo).items():
            if ok or not a.refresh and not glossary.violations(t, g):     # glossary changed since? translate again
                cache[t] = g
                reused += 1
                if ok:
                    checked.add(t)
    todo = [t for t in todo if t not in cache]
    if memory:
        print(f"translation memory: {reused} texts reused, {len(todo)} to translate")
    # corrections can be applied without the model: everything is in the memory already
    if todo and a.provider == "local" and not local_ok(a.server):
        print(f"No model server at {a.server}. Start one first, for example:\n"
              f"  dofit run <model>             (https://github.com/revolte/dofit)\n"
              f"  or llama-server -m <model.gguf> --port 8080\n"
              f"  or pass --server http://127.0.0.1:11434 --model <ollama model>\n"
              f"  or translate online with a free key: --provider gemini | openrouter",
              file=sys.stderr)
        return 1
    review = []                          # (text, missing glossary terms) for the person to check

    # 2. translate in batches that may span pages, `--parallel` requests at a time
    chunks = list(batches(todo, a.batch_chars))
    total = sum(len(t) for t in todo) or 1
    done_chars = 0

    def work(chunk):
        got = translate_batch(chunk, a, a.context, glossary=glossary)
        for i, (t, g) in enumerate(zip(chunk, got)):
            if g is None or glossary.violations(t, g):   # rejected, or glossary not followed:
                g2 = translate_batch([t], a, a.context, strict=False, glossary=glossary)[0]
                if g2 is not None and (g is None or len(glossary.violations(t, g2))
                                       < len(glossary.violations(t, g))):
                    got[i] = g2        # retry alone, keep it if it is better
        return chunk, got

    with ThreadPoolExecutor(max_workers=max(1, a.parallel)) as pool:
        results = pool.map(work, chunks)
        while True:
            try:
                chunk, got = next(results)
            except StopIteration:
                break
            except ProviderError as e:       # online quota used up, key refused, ...
                print(f"stopped: {e}", file=sys.stderr)
                print("The translations received so far are saved"
                      + (" in the translation memory" if memory else f" in {cache_path}")
                      + "; run the same command again later to continue.", file=sys.stderr)
                return 1
            for t, g in zip(chunk, got):
                if g is None:
                    print(f"  could not translate, kept: {t[:60]!r}")
                    continue
                cache[t] = g
                missing = glossary.violations(t, g)
                if missing:
                    review.append((t, missing))
                if memory:
                    memory.put(a.src, a.to, t, g, origin=os.path.basename(a.pdf))
            if not memory:
                with open(cache_path, "w", encoding="utf-8") as f:
                    json.dump(cache, f, ensure_ascii=False, indent=0)
            done_chars += sum(len(t) for t in chunk)
            el = time.time() - t0
            print(f"translated {done_chars * 100 // total}% of the text, {el:.0f} s so far, "
                  f"~{el / done_chars * (total - done_chars):.0f} s left", flush=True)

    # 3. write the translations into the pages
    n_done = 0
    for pno, paras in layout.items():
        for p in paras:
            p.translation = cache.get(p.text) if p.translatable else None
        fonts.load_page(doc[pno])
        n_done += rewrite_page(doc[pno], paras, fonts)
    doc.subset_fonts()
    doc.ez_save(out)
    print(f"Saved {out}  ({n_done} text blocks translated in {time.time() - t0:.0f} s)")
    if review:
        print(f"\nPlease check {len(review)} text(s) where a glossary term was not used "
              f"(fix them with `pdftranslate memory export/import`):")
        for t, missing in review:
            terms = "; ".join(f"{s} => {d}" for s, d in missing)
            print(f"  - {t[:70]!r}\n      expected: {terms}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
