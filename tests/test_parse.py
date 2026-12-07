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
        # case vide héritée de la ligne de catégorie 0100000
        self.assertEqual(self.m["Dimoxystrobin"]["apple"][0]["value"], "0,01 (*)")
        self.assertEqual(self.m["Dimoxystrobin"]["apple"][0]["inherited_from"], "0100000")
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

    def test_the_products_and_multiple_exceptions(self):
        t = parse_transitional("Regulation (EC) No 396/2005 as it stood before being amended by this Regulation shall "
                               "continue to apply to the products which were placed on the market in the Union before "
                               "5 May 2027.")
        self.assertTrue(t["has_transitional"])
        self.assertEqual(t["cutoff_date"], "2027-05-05")
        t = parse_transitional("Regulation (EC) No 396/2005 as it stood before being amended by this Regulation shall "
                               "continue to apply to products which were placed on the market in the Union before "
                               "29 January 2027, except for carbendazim in grapefruits, oranges, papayas and mangoes, "
                               "and for thiophanate-methyl in grapefruits, oranges, mandarins, papayas and mangoes.")
        self.assertEqual([e["pesticide"] for e in t["exceptions"]], ["carbendazim", "thiophanate-methyl"])
        self.assertIn("mandarins", t["exceptions"][1]["products"])


if __name__ == "__main__":
    unittest.main()


class TestMrlComparison(unittest.TestCase):
    def test_before_after(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        from mrl_db import MrlDB, change
        rows = [
            {"pesticide_residue_id": 1, "pesticide_residue_name": "Ethephon", "product_code": "0130010",
             "product_name": "Apples", "mrl_value": "3", "regulation_number": "Reg. (EU) No 1097/2013",
             "application_date": "10/05/2014", "applicability_text": "No longer applicable", "included_in_annex": "Annex II"},
            {"pesticide_residue_id": 1, "pesticide_residue_name": "Ethephon", "product_code": "0130010",
             "product_name": "Apples", "mrl_value": "0.6", "regulation_number": "Reg. (EU) 2020/1633",
             "application_date": "24/05/2021", "applicability_text": "Applicable", "included_in_annex": "Annex II"},
            {"pesticide_residue_id": 1, "pesticide_residue_name": "Ethephon", "product_code": "0130010",
             "product_name": "Apples", "mrl_value": "0.07", "regulation_number": "Reg. (EU) 2026/215",
             "application_date": "19/08/2026", "applicability_text": "Applicable", "included_in_annex": "Annex II"},
            {"pesticide_residue_id": 9, "pesticide_residue_name": "Ethephon-like (R)", "product_code": "0130010",
             "product_name": "Apples", "mrl_value": "9", "regulation_number": "Reg. (EU) 2026/2150",
             "application_date": "01/01/2027", "applicability_text": "Applicable", "included_in_annex": "Annex II"},
        ]
        db = MrlDB(rows)
        c = db.compare("Ethephon", "(UE) 2026/215", "0130010", "2026-08-19")
        self.assertEqual(c["before"]["value"], "0.6")
        self.assertEqual(c["after_db"]["value"], "0.07")
        ch = change("0.6", "0,07 (+)")
        self.assertEqual(ch["direction"], "baisse")
        self.assertAlmostEqual(ch["factor"], 8.6)
        self.assertEqual(change("0.01*", "0,01 (*)")["direction"], "inchangée")


def test_annex_footnote_is_not_application_date():
    from parse_act import parse_dates
    from datetime import date
    txt = ("This Regulation shall enter into force on the third day following that of its publication. "
           "Flupyradifurone For this product the MRL shall apply from 10 May 2022 0253000 grape leaves.")
    r = parse_dates(txt, date(2026, 4, 1))
    assert r["application"] == [] and r["key_date"] == "2026-04-04"
