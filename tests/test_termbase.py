import os
import tempfile
import unittest

from pdftranslate.termbase import Glossary, Memory, lang_key


class GlossaryTests(unittest.TestCase):
    def setUp(self):
        self.g = Glossary([("ashing", "calcination"), ("sulfated ashing", "calcination sulfatée"),
                           ("analytical blank", "blanc analytique"), ("ETHOS UP", "ETHOS UP"),
                           ("muffle furnace", "four à moufle")])

    def test_find_is_case_insensitive_and_longest_first(self):
        found = self.g.find("Sulfated Ashing for ETHOS UP users")
        self.assertIn(("sulfated ashing", "calcination sulfatée"), found)
        self.assertNotIn(("ashing", "calcination"), found)     # covered by the longer term
        self.assertIn(("ETHOS UP", "ETHOS UP"), found)

    def test_plural_and_word_boundaries(self):
        self.assertTrue(self.g.find("two muffle furnaces"))
        self.assertFalse(self.g.find("flashing lights"))       # 'ashing' inside a word

    def test_violations_tolerate_accents_case_and_plural(self):
        self.assertEqual(self.g.violations("Fast ashing", "CALCINATION RAPIDE"), [])
        self.assertEqual(self.g.violations("Muffle furnaces", "Fours à moufle"), [])
        self.assertEqual(self.g.violations("Sulfated ashing", "Calcination sulfatee"), [])
        prep = Glossary([("sample preparation", "préparation des échantillons")])
        self.assertEqual(prep.violations("sample preparation", "préparation d'échantillons"), [])
        self.assertEqual(prep.violations("sample preparation", "la préparation de l'échantillon"), [])
        self.assertTrue(prep.violations("sample preparation", "prélèvement des échantillons"))
        self.assertEqual(self.g.violations("Fast ashing", "Cendrage rapide"),
                         [("ashing", "calcination")])

    def test_hint_lists_only_terms_present(self):
        h = self.g.hint(["Lower analytical blanks", "ETHOS UP"])
        self.assertIn("analytical blank => blanc analytique", h)
        self.assertIn("ETHOS UP => ETHOS UP  (keep as is)", h)
        self.assertNotIn("moufle", h)
        self.assertEqual(self.g.hint(["nothing here"]), "")

    def test_load_csv_with_comments_and_semicolons(self):
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8") as f:
            f.write("# source;target\nashing;calcination\nvessel;réacteur\n\n")
        try:
            g = Glossary.load([f.name])
            self.assertEqual(len(g), 2)
            self.assertEqual(g.find("high-pressure vessels"), [("vessel", "réacteur")])
        finally:
            os.unlink(f.name)


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.m = Memory(os.path.join(self.dir, "tm.sqlite"))

    def test_put_get_and_language_keys(self):
        self.m.put("English", "French", "Fast  ashing", "Calcination rapide", origin="a.pdf")
        self.assertEqual(self.m.get("english", "FRENCH", ["Fast ashing"]),
                         {"Fast ashing": ("Calcination rapide", False)})
        self.assertEqual(self.m.get("English", "Arabic", ["Fast ashing"]), {})
        self.assertEqual(lang_key("the source language"), "auto")

    def test_checked_entries_are_not_overwritten_by_the_model(self):
        self.m.put("English", "French", "Go direct", "Allez direct", checked=True)
        self.assertFalse(self.m.put("English", "French", "Go direct", "Accès direct"))
        self.assertEqual(self.m.get("English", "French", ["Go direct"])["Go direct"],
                         ("Allez direct", True))

    def test_export_fix_import_round_trip(self):
        self.m.put("English", "French", "Go direct", "Accès direct", origin="b.pdf")
        self.m.put("English", "French", "Our people", "Notre personnel", origin="b.pdf")
        path = os.path.join(self.dir, "fix.csv")
        self.assertEqual(self.m.export_csv(path, "English", "French"), 2)
        with open(path, encoding="utf-8-sig") as f:
            text = f.read().replace("Accès direct", "Allez droit au but")
        with open(path, "w", encoding="utf-8-sig") as f:
            f.write(text)
        self.assertEqual(self.m.import_csv(path), 1)           # only the corrected row
        self.assertEqual(self.m.get("English", "French", ["Go direct"])["Go direct"],
                         ("Allez droit au but", True))
        self.assertEqual(self.m.get("English", "French", ["Our people"])["Our people"][1], False)


if __name__ == "__main__":
    unittest.main()


class MigrateTest(unittest.TestCase):
    def test_moves_modelfit_data_once(self):
        from unittest import mock
        from pdftranslate import termbase as tb
        with tempfile.TemporaryDirectory() as d:
            cfg, data = os.path.join(d, "config"), os.path.join(d, "share")
            os.makedirs(os.path.join(cfg, "modelfit", "glossary"))
            os.makedirs(os.path.join(data, "modelfit"))
            with open(os.path.join(cfg, "modelfit", "glossary", "english-french.csv"), "w") as f:
                f.write("ashing,calcination\n")
            with open(os.path.join(data, "modelfit", "memory.sqlite"), "w") as f:
                f.write("x")
            with mock.patch.multiple(tb, CONFIG=os.path.join(cfg, "pdftranslate"),
                                     OLD_CONFIG=os.path.join(cfg, "modelfit"),
                                     DATA=os.path.join(data, "pdftranslate"),
                                     OLD_DATA=os.path.join(data, "modelfit")):
                self.assertEqual(len(tb.migrate_old_data()), 2)
                self.assertTrue(os.path.exists(os.path.join(cfg, "pdftranslate", "glossary",
                                                            "english-french.csv")))
                self.assertTrue(os.path.exists(os.path.join(data, "pdftranslate", "memory.sqlite")))
                self.assertEqual(tb.migrate_old_data(), [])   # nothing left to move
