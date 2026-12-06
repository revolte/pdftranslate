"""One translation job of the web app, in its own process (python -m pdftranslate.webjob DIR).

The web server never opens an uploaded PDF itself: a damaged or hostile file can then
only stop its own job. Reads DIR/job.json and DIR/source.pdf; writes result.pdf, the
page previews and texts.json (the texts a person can correct).
"""
import json
import os
import sys

from . import translate as tr
from .termbase import Memory

PREVIEW_DPI = 90


def main(folder):
    with open(os.path.join(folder, "job.json"), encoding="utf-8") as f:
        job = json.load(f)
    src, dst = os.path.join(folder, "source.pdf"), os.path.join(folder, "result.pdf")
    max_pages = int(os.environ.get("PDFTRANSLATE_MAX_PAGES", "60"))
    try:
        doc = tr.pymupdf.open(src, filetype="pdf")
        pages = doc.page_count
    except Exception:
        print("This file could not be read as a PDF.")
        return 1
    if doc.needs_pass:
        print("This PDF is protected by a password. Remove it first.")
        return 1
    if not 0 < pages <= max_pages:
        print(f"This PDF has {pages} pages; the limit is {max_pages}.")
        return 1

    argv = [src, f"--to={job['to']}", f"--output={dst}", f"--provider={job['provider']}",
            f"--context={job['context']}"]
    if job["src"]:
        argv.append(f"--from={job['src']}")
    if os.environ.get("PDFTRANSLATE_MODEL"):
        argv.append("--model=" + os.environ["PDFTRANSLATE_MODEL"])
    if os.environ.get("PDFTRANSLATE_SERVER"):
        argv.append("--server=" + os.environ["PDFTRANSLATE_SERVER"])
    code = tr.main(argv)
    if code:
        return code

    print("making the preview", flush=True)
    texts, seen = [], set()
    memory = Memory()
    for n, page in enumerate(doc, 1):
        paras = [p for p in tr.paragraphs(page) if p.translatable and p.text not in seen]
        seen.update(p.text for p in paras)
        known = memory.get(job["src"], job["to"], [p.text for p in paras])
        texts += [{"page": n, "source": p.text, "translation": known[p.text][0]}
                  for p in paras if p.text in known]
    result = tr.pymupdf.open(dst)
    for name, d in (("a", doc), ("b", result)):
        for n, page in enumerate(d, 1):
            page.get_pixmap(dpi=PREVIEW_DPI).save(os.path.join(folder, f"{name}{n}.png"))
    with open(os.path.join(folder, "texts.json"), "w", encoding="utf-8") as f:
        json.dump({"pages": [[round(p.rect.width), round(p.rect.height)] for p in doc], "texts": texts}, f, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
