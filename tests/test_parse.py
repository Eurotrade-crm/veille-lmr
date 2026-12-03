import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from parse_act import (fruit_matrix, parse_act, parse_transitional, pesticides_from_title,  # noqa: E402
                       transitional_applies)

CFG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
FRUITS = {f["id"]: f for f in CFG["fruits"]}
HTML = (ROOT / "tests" / "fixtures" / "sample_act.html").read_text(encoding="utf-8")


class TestParse(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p = parse_act(HTML, CFG["fruits"])
        cls.m = fruit_matrix(cls.p, CFG["fruits"])

    def test_pesticides(self):
        self.assertEqual([x.lower() for x in self.p["pesticides"]], ["dimoxystrobin", "ethephon", "propamocarb"])

    def test_dates(self):
        d = self.p["dates"]
        self.assertEqual(d["publication"], "2026-01-30")
        self.assertEqual(d["entry_into_force"], "2026-02-19")
        self.assertEqual(d["key_date"], "2026-08-19")

    def test_transitional(self):
        t = self.p["transitional"]
        self.assertTrue(t["has_transitional"])
        self.assertEqual(t["cutoff_date"], "2026-08-19")
        self.assertFalse(transitional_applies(t, "Ethephon", FRUITS["apple"]))
        self.assertTrue(transitional_applies(t, "Ethephon", FRUITS["pear"]))
        self.assertTrue(transitional_applies(t, "Propamocarb", FRUITS["apple"]))

    def test_matrix(self):
        self.assertEqual(self.m["Ethephon"]["apple"][0]["value"], "0,07 (+)")
        self.assertEqual(self.m["Dimoxystrobin"]["banana"][0]["annex"], "Annexe V")
        self.assertIn("pomegranate", self.m["Ethephon"])
        # 'Star apples' et 'Granate apples' ne doivent pas être pris pour des pommes
        self.assertEqual([r["code"] for r in self.m["Ethephon"]["apple"]], ["0130010"])
        self.assertNotIn("mango", self.m["Ethephon"])

    def test_title_variants(self):
        self.assertEqual(pesticides_from_title(
            "as regards maximum residue levels for 2,4-D, fluazifop-P and potassium phosphonate in or on certain products"),
            ["2,4-D", "fluazifop-P", "potassium phosphonate"])

    def test_no_transitional_and_import_wording(self):
        self.assertFalse(parse_transitional("This Regulation shall enter into force on the twentieth day.")["has_transitional"])
        t = parse_transitional("Regulation (EC) No 396/2005 as it stood before being amended by this Regulation shall "
                               "continue to apply to products which were produced in the Union or imported into the "
                               "Union before 5 March 2027.")
        self.assertEqual(t["cutoff_date"], "2027-03-05")
        self.assertEqual(t["exceptions"], [])


if __name__ == "__main__":
    unittest.main()
