"""pdftranslate: translate a PDF and keep its layout.

Usage:
  pdftranslate FILE.pdf --to French [options]   # translate (see --help)
  pdftranslate memory stats|export|import       # look at and correct the translation memory
  pdftranslate web                              # web app for a small team (see README)
"""
import sys

from . import __version__


def _safe_console():
    """Windows consoles and redirected output may use a code page without é, →, ...:
    print a replacement character rather than crash."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except (ValueError, OSError):
                pass


def main(argv=None):
    _safe_console()
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] in (["--version"], ["-V"]):
        print(f"pdftranslate {__version__}")
        return 0
    from . import termbase, translate
    for path in termbase.migrate_old_data(translate.FONT_CACHE):
        print(f"moved from modelfit's folder: {path}")
    if argv[:1] == ["memory"]:
        return termbase.main(argv[1:])
    if argv[:1] == ["web"]:
        try:
            from . import web
        except ImportError as e:
            print(f"The web app needs more packages ({e.name}):  pip install \".[web]\"", file=sys.stderr)
            return 1
        return web.main(argv[1:])
    if argv[:1] == ["translate"]:   # `pdftranslate translate FILE` also works
        argv = argv[1:]
    return translate.main(argv)


if __name__ == "__main__":
    sys.exit(main())
