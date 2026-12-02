import unittest

from modelfit import translate as tr


class FontNames(unittest.TestCase):
    def test_styles(self):
        cases = {
            "AAAAAA+Roboto-CondensedLight": ("roboto-condensed", 300, False, True),
            "HelveticaNeueLTStd-MdCnO": ("helvetica-neue", 500, True, True),
            "FiraSans-Bold": ("fira-sans", 700, False, False),
            "Arial-BoldItalicMT": ("arial", 700, True, False),
            "TimesNewRomanPSMT": ("times-new-roman", 400, False, False),
            "OpenSans-SemiBold": ("open-sans", 600, False, False),
        }
        for name, (slug, weight, italic, condensed) in cases.items():
            st = tr.font_style(name)
            self.assertEqual((st["slug"], st["weight"], st["italic"], st["condensed"]),
                             (slug, weight, italic, condensed), name)
        self.assertTrue(tr.font_style("TimesNewRomanPSMT")["serif"])

    def test_flags_used_when_name_is_plain(self):
        self.assertEqual(tr.font_style("Foo", flags=16)["weight"], 700)
        self.assertTrue(tr.font_style("Foo", flags=2)["italic"])


def line(x0, x1, text, size=10, y=0):
    return {"bbox": (x0, y, x1, y + size), "spans": [{"text": text, "size": size, "font": "F",
                                                     "color": 0, "bbox": (x0, y, x1, y + size)}]}


class Reflow(unittest.TestCase):
    def test_wrapped_sentence_continues(self):
        self.assertTrue(tr.continues(line(40, 280, "Principes : décomposition thermique,"),
                                     line(40, 200, "amalgamation et absorption"), 290))

    def test_short_line_then_capital_is_new_item(self):
        self.assertFalse(tr.continues(line(40, 195, "Fonction de sauvegarde automatique"),
                                      line(40, 153, "Autodiagnostic du système"), 290))
        self.assertFalse(tr.continues(line(40, 230, "une balance analytique"),
                                      line(40, 200, "1 port LAN pour la connexion"), 290))

    def test_full_line_then_capital_continues(self):
        self.assertTrue(tr.continues(line(40, 288, "commande sans fil grâce à"),
                                     line(40, 120, "Milestone Connect"), 290))

    def test_sentence_end_breaks(self):
        self.assertFalse(tr.continues(line(40, 288, "Fin de la phrase."),
                                      line(40, 120, "Nouvelle phrase"), 290))


class Stacking(unittest.TestCase):
    def test_wrapped_lines_overlap_table_cells_do_not(self):
        self.assertTrue(tr.stacked((40, 0, 280, 10), (40, 12, 200, 22)))      # wrapped text
        self.assertTrue(tr.stacked((60, 0, 260, 10), (110, 12, 210, 22)))     # centred
        self.assertFalse(tr.stacked((391, 0, 445, 10), (32, 12, 105, 22)))    # next row, other column


class Replies(unittest.TestCase):
    def test_parse_json_with_chatter(self):
        self.assertEqual(tr.parse_json('Sure! {"1": "a", "2": "b"} done'), {"1": "a", "2": "b"})
        self.assertEqual(tr.parse_json("no json"), {})

    def test_batches_respect_limit(self):
        got = list(tr.batches(["a" * 10] * 5, 25))
        self.assertEqual([len(b) for b in got], [2, 2, 1])

    def test_pages(self):
        self.assertEqual(tr.parse_pages("1-2,5", 4), [0, 1])
        self.assertEqual(tr.parse_pages(None, 3), [0, 1, 2])

    def test_letter_spacing_round_trip(self):
        plain, words = tr.unspace("MILESTONE C O N N E C T")
        self.assertEqual((plain, words), ("MILESTONE CONNECT", ["CONNECT"]))
        self.assertEqual(tr.respace("MILESTONE CONNECT", words), "MILESTONE C O N N E C T")
        self.assertEqual(tr.unspace("Type A B test")[1], [])

    def test_plausible_catches_shifted_answers(self):
        self.assertFalse(tr.plausible("The Game Changer in Microwave Synthesis", ""))
        self.assertFalse(tr.plausible("synthWAVE", "Le Changement de Jeu dans la Synthèse Micro-ondes"))
        self.assertTrue(tr.plausible("synthWAVE", "synthWAVE"))
        self.assertFalse(tr.plausible("Advanced Flexible", "Plateforme de Synthèse Micro-ondes Flexible Avancée"))
        self.assertTrue(tr.plausible("Fast ashing in minutes", "Calcination rapide en quelques minutes"))

    def test_needs_translation(self):
        self.assertFalse(tr.needs_translation("0.003 ng Hg"[:5]))
        self.assertFalse(tr.needs_translation("≤ 1 %"))
        self.assertTrue(tr.needs_translation("Plage de travail"))


@unittest.skipIf(tr.pymupdf is None, "PyMuPDF not installed")
class Layout(unittest.TestCase):
    def test_round_trip_keeps_position(self):
        pymupdf = tr.pymupdf
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text((50, 100), "Bonjour le monde", fontsize=12, color=(1, 0, 0))
        page.insert_text((50, 200), "12345", fontsize=12)
        paras = tr.paragraphs(page)
        self.assertEqual([p.text for p in paras], ["Bonjour le monde", "12345"])
        paras[0].translation = "Hello world"
        fonts = tr.Fonts(doc, rtl=False)
        fonts.load_page(page)
        self.assertEqual(tr.rewrite_page(page, paras, fonts), 1)
        words = page.get_text("words")
        hello = [w for w in words if w[4] == "Hello"][0]
        self.assertAlmostEqual(hello[0], 50, delta=3)
        self.assertAlmostEqual(hello[3], 100, delta=5)
        self.assertNotIn("Bonjour", page.get_text())
        self.assertIn("12345", page.get_text())

    def _rewrite(self, page, translations):
        paras = tr.paragraphs(page)
        for p in paras:
            p.translation = translations.get(p.text)
        fonts = tr.Fonts(page.parent, rtl=False)
        fonts.load_page(page)
        tr.rewrite_page(page, paras, fonts)
        return [(sp["text"], sp["size"], sp["bbox"]) for b in page.get_text("dict")["blocks"]
                for ln in b.get("lines", []) for sp in ln["spans"] if sp["text"].strip()]

    def test_longer_one_line_item_uses_its_column(self):
        page = tr.pymupdf.open().new_page()
        page.insert_text((72, 100), "Key features:", fontsize=11)
        page.insert_text((72, 140), "A long body line that sets how wide the text column is here.",
                         fontsize=11)
        spans = self._rewrite(page, {"Key features:": "Caractéristiques principales :"})
        size = [s for t, s, _ in spans if t.startswith("Caract")][0]
        self.assertGreaterEqual(size, 11 * tr.MIN_SCALE - 0.01)   # was shrunk to ~5 pt

    def test_blocked_one_line_item_wraps_instead_of_shrinking(self):
        page = tr.pymupdf.open().new_page()
        page.insert_text((72, 100), "Key features:", fontsize=11)
        page.insert_text((160, 100), "Other column", fontsize=11)
        spans = self._rewrite(page, {"Key features:": "Caractéristiques principales du produit :"})
        mine = [(s, b) for t, s, b in spans if "Other" not in t and "column" not in t]
        self.assertGreater(len({round(b[1]) for _, b in mine}), 1)       # two lines
        self.assertTrue(all(s >= 11 * tr.MIN_SCALE - 0.01 for s, _ in mine))
        self.assertTrue(all(b[2] <= 160 for _, b in mine))              # not over the neighbour

    def test_one_line_item_stops_before_a_picture(self):
        pymupdf = tr.pymupdf
        page = pymupdf.open().new_page()
        page.insert_text((72, 100), "Key features:", fontsize=11)
        page.insert_text((72, 160), "A long body line that sets how wide the text column is here.",
                         fontsize=11)
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 8, 8), False)
        page.insert_image(pymupdf.Rect(200, 85, 260, 125), pixmap=pix, keep_proportion=False)
        spans = self._rewrite(page, {"Key features:": "Caractéristiques principales du produit :"})
        mine = [b for t, _, b in spans if "long body" not in t and "column" not in t]
        self.assertTrue(all(b[2] <= 200 for b in mine))


if __name__ == "__main__":
    unittest.main()
