# pdftranslate

**Translate a PDF and keep it looking exactly like the original.**

Each paragraph's text is taken off the page and its translation is written back into
the same box, with the same font, size, colour, weight, alignment and bullet indent.
Images, colours, lines and graphics stay untouched. Text is shrunk only when the
translation would not fit, and only a little; otherwise it wraps within its column.

By default it uses **your own model on your own PC**: nothing leaves the machine.
It can also use a free online service (Google Gemini, OpenRouter) with your own key.

Fonts: the PDF's own embedded font when it has every character the translation needs,
otherwise the same free font from [Fontsource](https://fontsource.org) (only the font
name is sent), otherwise the closest system font.

## Install

```bash
pip install .            # from this folder (Python 3.9+); installs PyMuPDF
# or, to keep it isolated:
pipx install .
```

## Quick start

**With a local model** (any OpenAI-compatible server on port 8080). The easiest way to
start one that fits your machine is [modelfit](https://github.com/revolte/ai-modules):

```bash
modelfit run ~/llm-models/Qwen3.6-35B-A3B-MTP-UD-IQ4_NL.gguf     # or: llama-server -m MODEL.gguf --port 8080
pdftranslate brochure.pdf --from English --to French \
    --context "lab instrument brochure; ashing = calcination"
# -> brochure_FR.pdf
```

With Ollama: `--server http://127.0.0.1:11434 --model qwen3:8b`.

**Online, with a free key** (the document's text is sent to the service; free tiers may
use it to improve their models):

```bash
export GEMINI_API_KEY=...          # https://aistudio.google.com/apikey
pdftranslate brochure.pdf --to French --provider gemini
# or OPENROUTER_API_KEY and --provider openrouter (https://openrouter.ai/keys)
```

On Windows, use PowerShell; set a key with `setx GEMINI_API_KEY <key>` and open a new window.

Useful options (`pdftranslate --help` lists them all):

| Option | What it does |
|---|---|
| `--pages 1-3,5` | Translate only these pages. |
| `-o OUT.pdf` | Output file (default `<name>_<LANG>.pdf`). |
| `--context TEXT` | What the document is about and key terms; helps terminology. |
| `--think` | Let hybrid models think before answering (slower). |
| `--batch-chars N` | Source characters per request (2500 local, 6000 online). |
| `--parallel N` | Requests at once (start the server with `-np N`). |

Translations are also cached in `OUT.pdf.cache.json`, so an interrupted run resumes.
Scanned PDFs (no text layer) are left as they are.

## Glossary and translation memory

**Glossary.** A CSV file of terms that must always be translated the same way. For
`--from English --to French` it is loaded from `~/.config/pdftranslate/glossary/english-french.csv`
(more files with `--glossary FILE`):

```
# source term,target term   (same on both sides = keep as is)
ashing,calcination
analytical blank,blanc analytique
ETHOS UP,ETHOS UP
```

Only the terms that occur in a batch are sent to the model, in the request itself (the system
prompt stays identical, so the server keeps reusing its cache). Each translation is then checked;
plurals, gender endings, accents and small linking words (*de/des/d'*) are tolerated. A text that
still misses a term is retried alone and, if needed, listed at the end for you to check.

**Translation memory.** Every translated text is stored in `~/.local/share/pdftranslate/memory.sqlite`
and reused by all later documents, without the model. Translating the same 20-page brochure
again takes 1 s instead of ~4 min. A second brochure reused 12% of its text. To correct wording:

```bash
pdftranslate memory stats
pdftranslate memory export fixes.csv --from English --to French   # open in a spreadsheet, fix 'translation'
pdftranslate memory import fixes.csv                              # corrections win from now on
```

`--refresh` translates again anyway; `--no-memory` neither reads nor writes the memory.

Coming from `modelfit translate`: the first run moves your glossary, memory and font cache
from the `modelfit` folders to the `pdftranslate` ones.

## Speed

Full 20-page brochure, English to French, Qwen3.6-35B-A3B IQ4_NL with llama.cpp + MTP,
no memory: 211 s on a ThinkPad P16v (RTX 2000 Ada 8 GB, 30 GB RAM), 403 s on a laptop
with an RTX 4050 6 GB and 15 GB RAM.

## Development

```bash
python -m unittest discover -s tests -t .
```

## License

MIT
