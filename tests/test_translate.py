import unittest
from unittest import mock

from pdftranslate import translate as tr


class FontNames(unittest.TestCase):
    def test_styles(self):
        cases = {
            "AAAAAA+Roboto-CondensedLight": ("roboto-condensed", 300, False, True),
            "HelveticaNeueLTStd-MdCnO": ("helvetica-neue", 500, True, True),
            "FiraSans-Bold": ("fira-sans", 700, False, False),
            "Arial-BoldItalicMT": ("arial", 700, True, False),
            "TimesNewRomanPSMT": ("times-new-roman", 400, False, False),
            "OpenSans-SemiBold": ("open-sans", 600, False, False),
            "Arial Nova": ("arial-nova", 400, False, False),      # PowerPoint: crashed the download
            "BCDEEE+Arial Nova Light": ("arial-nova", 300, False, False),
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

    def test_word_ending_a_sentence_is_not_an_address(self):
        first = line(50, 275, "The oven heats up to 24 samples at the same")
        self.assertTrue(tr.continues(first, line(50, 285, "time. Sensors measure the temperature"), 385))
        self.assertFalse(tr.continues(first, line(50, 130, "www.example.com"), 385))
        self.assertFalse(tr.continues(first, line(50, 130, "info@example.com"), 385))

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

    def _heading_over_indented_list(self):
        page = tr.pymupdf.open().new_page()
        page.insert_text((320, 100), "Main features", fontsize=11)
        page.insert_text((340, 115), "Touch screen with stored methods", fontsize=11)
        return page

    def test_heading_over_indented_list_uses_free_space_on_the_right(self):
        spans = self._rewrite(self._heading_over_indented_list(),
                              {"Main features": "Caractéristiques principales"})
        size = [s for t, s, _ in spans if t.startswith("Caract")][0]
        self.assertGreaterEqual(size, 11 * tr.MIN_SCALE - 0.01)   # was shrunk to ~7 pt

    def test_heading_does_not_widen_across_a_vertical_line(self):
        page = self._heading_over_indented_list()
        page.draw_line((415, 80), (415, 105), width=0.5)
        spans = self._rewrite(page, {"Main features": "Caractéristiques principales"})
        self.assertTrue(all(b[2] <= 415 for t, _, b in spans if "Touch" not in t))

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

    def _texts(self, page):
        return [p.text for p in tr.paragraphs(page)]

    def test_rule_between_lines_separates_items(self):
        page = tr.pymupdf.open().new_page()
        page.insert_text((72, 100), "EXPERTISE AND KNOW-HOW", fontsize=16)
        page.draw_line((72, 106), (300, 106), width=0.5)
        page.insert_text((72, 124), "RELIABLE RESULTS", fontsize=16)
        self.assertEqual(self._texts(page), ["EXPERTISE AND KNOW-HOW", "RELIABLE RESULTS"])

    def test_short_lowercase_list_lines_are_separate(self):
        page = tr.pymupdf.open().new_page()
        page.insert_text((72, 100), "A long body line that sets how wide the text column is here.",
                         fontsize=11)
        page.insert_text((72, 140), "for UltraFAST Heating", fontsize=14)
        page.insert_text((72, 158), "for Sulfated Ashing", fontsize=14)
        texts = self._texts(page)
        self.assertIn("for UltraFAST Heating", texts)
        self.assertIn("for Sulfated Ashing", texts)

    def test_title_broken_before_lowercase_stays_one_item(self):
        page = tr.pymupdf.open().new_page()
        page.insert_text((72, 100), "A long body line that sets how wide the text column is here.",
                         fontsize=11)
        page.insert_text((72, 140), "The Game Changer", fontsize=14)
        page.insert_text((72, 158), "in Microwave Synthesis", fontsize=14)
        self.assertIn("The Game Changer in Microwave Synthesis", self._texts(page))

    def _picture(self, page, rect):
        pix = tr.pymupdf.Pixmap(tr.pymupdf.csRGB, tr.pymupdf.IRect(0, 0, 8, 8), False)
        page.insert_image(tr.pymupdf.Rect(rect), pixmap=pix, keep_proportion=False)

    def _centred(self, page, text, mid, y, size):
        w = tr.pymupdf.get_text_length(text, fontsize=size)
        page.insert_text((mid - w / 2, y), text, fontsize=size)

    def test_caption_under_picture_is_centred_and_uses_its_width(self):
        page = tr.pymupdf.open().new_page()
        self._picture(page, (60, 60, 260, 160))
        self._centred(page, "HIGH SAMPLE", 160, 180, 14)      # two lines of about equal width:
        self._centred(page, "THROUGHPUT", 160, 197, 14)       # left or centred? the picture says
        paras = tr.paragraphs(page)
        self.assertEqual([p.align for p in paras], ["center"])
        spans = self._rewrite(page, {"HIGH SAMPLE THROUGHPUT": "FORT DÉBIT D'ÉCHANTILLONS"})
        for _, size, box in spans:                            # was ~8 pt and off-centre
            self.assertGreaterEqual(size, 14 * tr.MIN_SCALE - 0.01)
            self.assertAlmostEqual((box[0] + box[2]) / 2, 160, delta=3)
            self.assertTrue(60 <= box[0] and box[2] <= 260)   # within the picture's width
        self.assertGreater(max(b[2] - b[0] for _, _, b in spans), 110)   # wider than the English

    def test_left_aligned_block_over_picture_stays_left(self):
        page = tr.pymupdf.open().new_page()
        self._picture(page, (0, 60, 400, 300))
        for i, t in enumerate(("AT MILESTONE", "WE HELP", "CHEMISTS")):
            page.insert_text((150, 330 + 30 * i), t, fontsize=24)
        self.assertEqual({p.align for p in tr.paragraphs(page)}, {"left"})

    def test_text_does_not_wrap_out_of_its_coloured_band(self):
        page = tr.pymupdf.open().new_page()
        page.draw_rect((0, 200, 500, 262), color=None, fill=(0.4, 0.5, 0.6))
        page.insert_text((100, 250), "CHEMISTS", fontsize=40, color=(1, 1, 1))
        spans = self._rewrite(page, {"CHEMISTS": "LES CHIMISTES"})
        self.assertTrue(spans)
        self.assertTrue(all(b[3] <= 263 for _, _, b in spans))     # was wrapped below the band

    def test_widened_text_stops_at_a_coloured_panel(self):
        page = tr.pymupdf.open().new_page()
        page.draw_rect((230, 60, 500, 160), color=None, fill=(0.4, 0.5, 0.6))
        page.insert_text((72, 120), "INVESTMENT", fontsize=22)
        page.insert_text((72, 300), "A long body line that sets how wide the text column is here.", fontsize=14)
        spans = self._rewrite(page, {"INVESTMENT": "INVESTISSEMENT"})
        self.assertTrue(all(b[2] <= 230 for t, _, b in spans if t.startswith("INVEST")))

    def test_title_in_mixed_sizes_keeps_its_line_order(self):
        page = tr.pymupdf.open().new_page()
        page.insert_text((72, 100), "THE PERFECT", fontsize=43)
        page.insert_text((72, 126), "TOOL FOR ANY", fontsize=30)
        page.insert_text((72, 164), "APPLICATION", fontsize=43)
        self.assertEqual(sorted(self._texts(page)), ["APPLICATION", "THE PERFECT", "TOOL FOR ANY"])

    def _justified(self, page, lines, x0, x1, y, size=11, pitch=16):
        """Lines stretched to x1 (the last one is not), as in a justified paragraph."""
        for i, t in enumerate(lines):
            words = t.split()
            space = tr.pymupdf.get_text_length(" ", fontsize=size)
            if i < len(lines) - 1:
                used = sum(tr.pymupdf.get_text_length(w, fontsize=size) for w in words)
                space = (x1 - x0 - used) / (len(words) - 1)
            self._words(page, words, x0, space, y + i * pitch, size)

    def test_justified_paragraph_is_not_split(self):
        page = tr.pymupdf.open().new_page()
        page.insert_text((72, 60), "A much wider line elsewhere on the page that starts at the same left edge.",
                         fontsize=12)
        lines = ["The analyzer needs no preparation, removing", "the need for reagents and reducing the waste.",
                 "Its performance was verified by My Green Lab", "ACT Ecolabel, and it handles the data for data",
                 "import/export too."]
        self._justified(page, lines, 72, 320, 120)
        self.assertIn(" ".join(lines), self._texts(page))

    def test_paragraph_around_a_title_does_not_cover_it(self):
        page = tr.pymupdf.open().new_page()
        page.insert_text((72, 115), "MILESTONE", fontsize=24)
        first = ["Established in 1988 with offices in Italy and", "Germany and Japan, we operate worldwide now",
                 "through a large network of good distributors"]
        rest = ["of over one hundred exclusive partners, all providing our customers with premium support",
                "and application help in every country where our instruments are sold and used each day",
                "by chemists who need the most advanced instrumentation for preparing their samples and",
                "for analysis."]
        self._justified(page, first + ["x"], 260, 500, 100)
        page.add_redact_annot((255, 138, 270, 152))
        page.apply_redactions()
        self._justified(page, rest, 72, 500, 148)
        text = " ".join(first + rest)
        self.assertIn(text, self._texts(page))
        spans = self._rewrite(page, {text: text.replace("Established", "Fondée")})
        title = [tr.pymupdf.Rect(b) for t, _, b in spans if t == "MILESTONE"][0]
        self.assertTrue(any(t.startswith("Fond") for t, _, _ in spans))
        self.assertFalse([t for t, _, b in spans if t != "MILESTONE" and title.intersects(b) and b[1] < 130])

    def test_accent_on_first_line_of_a_tight_title_is_not_cut(self):
        def ink_top(text):
            page = tr.pymupdf.open().new_page()
            page.insert_text((72, 100), "LAB PRODUCTIVITY", fontsize=30)
            page.insert_text((72, 130), "and return on", fontsize=30)
            for p in (paras := tr.paragraphs(page)):
                p.translation = text
            self.assertEqual(len(paras), 1)
            paras[0].span["size"] = 30
            fonts = tr.Fonts(page.parent, rtl=False)
            tr.rewrite_page(page, paras, fonts)
            pix = page.get_pixmap(dpi=144, colorspace=tr.pymupdf.csGRAY)
            return next(y for y in range(pix.height) if min(pix.samples[y * pix.stride:(y + 1) * pix.stride]) < 128) / 2
        self.assertGreater(ink_top("EEE et retour sur") - ink_top("\u00c9\u00c9\u00c9 et retour sur"), 3)

    def test_line_does_not_start_with_a_colon(self):
        for width in range(20, 34):
            page = tr.pymupdf.open().new_page()
            page.insert_text((72, 100), "n" * width, fontsize=11)
            page.insert_text((72, 114), "n" * (width - 4), fontsize=11)
            paras = tr.paragraphs(page)
            for p in paras:
                p.translation = "Une fonction utile pour tous : le blanc"
            tr.rewrite_page(page, paras, tr.Fonts(page.parent, rtl=False))
            self.assertFalse([ln for ln in page.get_text().splitlines() if ln.strip()[:1] == ":"])

    def test_heading_keeps_the_space_for_its_bar(self):
        page = tr.pymupdf.open().new_page()
        page.insert_text((72, 100), "   FULL RECOVERY", fontsize=14)
        spans = self._rewrite(page, {"FULL RECOVERY": "TOTALE"})
        x0 = [b[0] for t, _, b in spans if "TOTALE" in t][0]
        self.assertAlmostEqual(x0, 72 + 3 * tr.pymupdf.get_text_length(" ", fontsize=14), delta=1)

    def test_letter_spaced_headings_are_translated_but_not_logos(self):
        page = tr.pymupdf.open().new_page()
        page.insert_text((72, 100), "M E R C U R Y", fontsize=30)
        page.insert_text((72, 200), "H E L P I N G", fontsize=6)
        self.assertEqual({p.text: p.translatable for p in tr.paragraphs(page)},
                         {"M E R C U R Y": True, "H E L P I N G": False})
        self.assertEqual(tr.respace_all("MERCURE", "MERCURY"), "M E R C U R E")
        self.assertEqual(tr.respace_all("DU MERCURE", "MERCURY"), "DU MERCURE")

    def test_product_card_text_is_one_item(self):
        page = tr.pymupdf.open().new_page()
        for i, lines in enumerate((("High Performance", "Microwave Digestion", "System"),
                                   ("Compact", "Microwave Oven"), ("Cleaning System",))):
            x = 54 + 140 * i
            page.draw_line((x, 100), (x + 110, 100), width=0.5)
            for k, t in enumerate(lines):
                page.insert_text((x, 114 + 13 * k), t, fontsize=11)
        texts = self._texts(page)
        self.assertIn("High Performance Microwave Digestion System", texts)
        self.assertIn("Compact", texts)            # "Microwave" would have fitted: a new item

    def test_centred_text_stays_inside_its_frame(self):
        page = tr.pymupdf.open().new_page()
        page.draw_rect((100, 100, 190, 130), width=0.5)
        self._centred(page, "UNI EN ISO 9001", 145, 112, 8)
        self._centred(page, "CERTIFIED", 145, 123, 8)
        paras = self._texts(page)
        spans = self._rewrite(page, {paras[0]: "CERTIFICATION UNI EN ISO 9001 VERSION 2008"})
        self.assertTrue(all(100 <= b[0] and b[2] <= 190 for _, _, b in spans), spans)

    def test_embedded_font_that_cannot_be_written_is_replaced(self):
        pymupdf = tr.pymupdf
        doc = pymupdf.open()
        page = doc.new_page()
        buf = pymupdf.Font("helv").buffer
        page.insert_font(fontname="F9", fontbuffer=buf)
        page.insert_text((72, 100), "Hello", fontname="F9", fontsize=12)
        self.assertTrue(tr.can_write(buf, "cff", pymupdf.Font(fontbuffer=buf)))
        fonts = tr.Fonts(doc, rtl=False)
        real = pymupdf.Page.insert_htmlbox

        def refuse(self, *a, css=None, **kw):
            if "probe" in css or "emb" in css:
                raise RuntimeError("substitute font creation is not implemented yet")
            return real(self, *a, css=css, **kw)
        with mock.patch.object(pymupdf.Page, "insert_htmlbox", refuse):
            fonts.load_page(page)
            paras = tr.paragraphs(page)
            paras[0].translation = "Bonjour"
            tr.rewrite_page(page, paras, fonts)
        self.assertIn("Bonjour", page.get_text())

    def test_symbol_font_glyphs_are_bullets(self):
        self.assertTrue(tr.is_bullet(""))      # Wingdings check mark (PowerPoint lists)
        self.assertTrue(tr.is_bullet("•"))
        self.assertFalse(tr.is_bullet("A"))
        self.assertFalse(tr.is_bullet("δ13C"))

    def _words(self, page, words, x0, gap, y, size=12):
        x = x0
        for w in words:
            page.insert_text((x, y), w, fontsize=size)
            x += tr.pymupdf.get_text_length(w, fontsize=size) + gap

    def test_widely_justified_line_is_joined(self):
        page = tr.pymupdf.open().new_page()
        self._words(page, ["Powerful", "software", "for", "results"], 42, 25, 100)
        page.insert_text((42, 114), "visualization from PC", fontsize=12)
        self.assertEqual(self._texts(page), ["Powerful software for results visualization from PC"])

    def test_row_of_labels_is_not_joined(self):
        page = tr.pymupdf.open().new_page()
        self._words(page, ["Beverage", "Ceramics", "Chemicals"], 42, 25, 100, size=8)
        self.assertEqual(len(self._texts(page)), 3)


if __name__ == "__main__":
    unittest.main()
