"""Analyse d'un règlement modifiant le Règlement (CE) n° 396/2005 (texte anglais EUR-Lex/Cellar).

Extrait :
  - Q0 les pesticides concernés (titre + en-têtes des tableaux d'annexe)
  - Q1 les LMR fixées pour les fruits suivis (lignes des tableaux d'annexe, par code produit)
  - Q2 la publication, l'entrée en vigueur et la ou les dates d'application
  - Q3 la clause transitoire (produits mis sur le marché / importés avant une date) et ses exceptions
  - des indices sur le statut d'approbation UE (considérants : non-renouvellement, etc.)
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from bs4 import BeautifulSoup

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], start=1)}
ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7,
    "eighth": 8, "ninth": 9, "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13,
    "fourteenth": 14, "fifteenth": 15, "sixteenth": 16, "seventeenth": 17, "eighteenth": 18,
    "nineteenth": 19, "twentieth": 20, "thirtieth": 30,
}
DATE_WORDS_RE = r"(\d{1,2})\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{4})"
CODE_RE = re.compile(r"^\d{7}$")


def norm(s: str) -> str:
    s = (s or "").replace("\xa0", " ").replace(" ", " ").replace(" ", " ")
    return re.sub(r"\s+", " ", s).strip()


def parse_word_date(s: str) -> date | None:
    m = re.search(DATE_WORDS_RE, s, re.I)
    if not m:
        return None
    return date(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1)))


def split_sentences(text: str) -> list[str]:
    # Coupe sur ". " suivi d'une majuscule / parenthèse, sans casser "No 396/2005" ni "30.1.2026".
    parts = re.split(r"(?<=[.;:])\s+(?=[A-Z(‘'\"])", text)
    return [p.strip() for p in parts if p.strip()]


def oxford_split(names: str) -> list[str]:
    """'a, b and c' -> [a, b, c]  (ne coupe pas '2,4-D' car pas d'espace après la virgule)."""
    names = names.strip()
    parts = re.split(r",\s+(?:and\s+)?|\s+and\s+", names)
    return [p.strip(" ,;") for p in parts if p.strip(" ,;")]


def plausible_name(s: str) -> bool:
    """Écarte les faux noms lus dans les en-têtes (valeurs '0,01 (*)', renvois, libellés de colonnes)."""
    s = (s or "").strip()
    if len(s) < 3 or re.match(r"^[\d(,.*+\s]", s) and not re.match(r"^\d,\d|^\(\w", s):
        return False
    if re.match(r"^\d+[,.]\d+\s*(\(|$)", s):
        return False
    return not re.search(r"\bcode\b|\bproducts?\b|\bgroups?\b|residues and maximum", s, re.I)


def clean_pesticide_name(s: str) -> str:
    s = norm(s)
    s = re.sub(r"\((?:\+|\*|F|R|A|L|ft\s*\d*|\d+)\)", "", s)  # marqueurs (+) (F) (R) (A) (ft) (1)
    s = re.sub(r"\s+", " ", s).strip(" ,;")
    return s


def base_name(s: str) -> str:
    """Nom simplifié pour rapprocher titre / tableaux / base UE : 'Propamocarb (sum of...)' -> 'propamocarb'."""
    s = clean_pesticide_name(s).lower()
    s = re.split(r"\s*\(|\s+expressed\s+as|\s+sum\s+of", s)[0]
    return s.strip()


# ----------------------------------------------------------------------------------------------
# Titre
# ----------------------------------------------------------------------------------------------

def pesticides_from_title(title: str) -> list[str]:
    t = norm(title)
    m = re.search(r"maximum residue levels? (?:of|for) (.+?)(?: in or on | in certain | in food| on certain|$)", t, re.I)
    if not m:  # ex. annexe IV : « … as regards Pythium oligandrum strain M1 and … »
        m = re.search(r"Annex IV to Regulation .*?as regards (.+)$", t, re.I)
    if not m:
        return []
    chunk = m.group(1)
    chunk = re.sub(r"^(?:the )?(?:active substances? )", "", chunk, flags=re.I)
    return [p for p in oxford_split(chunk) if plausible_name(p) and not p.lower().startswith("certain")]


# ----------------------------------------------------------------------------------------------
# Tableaux d'annexe
# ----------------------------------------------------------------------------------------------

def _expand_row(tr) -> list[str]:
    cells = []
    for c in tr.find_all(["td", "th"], recursive=False):
        span = int(c.get("colspan", 1) or 1)
        txt = norm(c.get_text(" "))
        cells.extend([txt] + [""] * (span - 1))
    return cells


def _annex_context(table) -> str:
    """Texte d'instruction qui précède le tableau (ex : 'In Annex II, the column for X is replaced')."""
    for p in table.find_all_previous(["p", "div", "td"], limit=40):
        if p.find_parent("table") is table:
            continue
        t = norm(p.get_text(" "))
        if re.search(r"Annex\s+(II|III|IV|V)\b", t) and len(t) < 600:
            return t
    return ""


def _annex_label(ctx: str) -> str:
    m = re.search(r"Annex\s+(IIIA|IIIB|III|II|IV|V)\b(?:,?\s*Part\s+([AB]))?", ctx)
    if not m:
        return ""
    lab = "Annexe " + m.group(1)
    if m.group(2):
        lab += " partie " + m.group(2)
    return lab


def parse_annex_tables(soup: BeautifulSoup, fruits: list[dict]) -> list[dict]:
    """Retourne une liste de blocs {annex, context, pesticides, rows:{fruit_id:[{code,product,values{pest:val}}]}}."""
    fruit_res = [(f, re.compile(f["name_regex"], re.I)) for f in fruits]
    blocks = []
    for table in soup.find_all("table"):
        if table.find_parent("table") is not None:
            # tableaux imbriqués (mise en page OJ) : on traite le plus interne qui contient les codes
            pass
        rows = [r for r in table.find_all("tr") if r.find_parent("table") is table]
        if not rows:
            continue
        expanded = [_expand_row(r) for r in rows]
        data_idx = [i for i, c in enumerate(expanded) if c and CODE_RE.match(c[0])]
        if len(data_idx) < 3:
            continue
        ncols = max(len(expanded[i]) for i in data_idx)
        if ncols < 3:
            continue
        first = data_idx[0]
        header = None
        for i in range(first - 1, -1, -1):
            cells = [c for c in expanded[i]]
            vals = [c for c in cells if c]
            if not vals:
                continue
            if all(re.fullmatch(r"\(?\d+\)?", v) for v in vals):
                continue  # ligne de numéros de colonnes
            header = cells
            break
        npest = ncols - 2
        if header is None:
            continue
        # aligne à droite (les cellules 'Code number' peuvent être en rowspan sur la ligne précédente)
        names_raw = header[-npest:] if len(header) >= npest else [""] * (npest - len(header)) + header
        pesticides = [clean_pesticide_name(n) for n in names_raw]
        ctx = _annex_context(table)
        block = {"annex": _annex_label(ctx), "context": ctx[:400], "pesticides": pesticides, "rows": {}}
        seen: dict[str, list[str]] = {}
        for i in data_idx:
            cells = expanded[i] + [""] * (ncols - len(expanded[i]))
            code, product = cells[0], cells[1]
            seen[code] = cells[2:2 + npest]
            # Case vide = valeur héritée de la ligne parente (sous-groupe, groupe puis catégorie)
            ancestors = [a for a in (code[:4] + "000", code[:3] + "0000", code[:2] + "00000") if a != code]
            vals, inherited = [], []
            for j in range(npest):
                v, src = cells[2 + j], None
                if not v:
                    for a in ancestors:
                        if a in seen and seen[a][j]:
                            v, src = seen[a][j], a
                            break
                vals.append(v)
                inherited.append(src)
            for f, rx in fruit_res:
                if code in f["codes"] or (rx.search(product) and code[:3] in {c[:3] for c in f["codes"]}):
                    values = {pesticides[j]: vals[j] for j in range(npest)}
                    if any(inherited):
                        values["_inherited"] = {pesticides[j]: inherited[j] for j in range(npest) if inherited[j]}
                    block["rows"].setdefault(f["id"], []).append(
                        {"code": code, "product": product, "values": values})
        blocks.append(block)
    return blocks


def annex_instructions(text: str) -> list[str]:
    idx = max(text.rfind("\nANNEX\n"), text.rfind("\nANNEX \n"))
    annex = text[idx:] if idx >= 0 else text
    out = []
    for line in annex.split("\n"):
        line = norm(line)
        if 15 < len(line) < 400 and re.search(r"\b(replaced|deleted|added|inserted|amended as follows)\b", line):
            if line not in out:
                out.append(line)
    return out[:25]


# ----------------------------------------------------------------------------------------------
# Dates et clause transitoire
# ----------------------------------------------------------------------------------------------

def parse_publication_date(text: str) -> date | None:
    head = text[:4000]
    m = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b", head)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    return None


def parse_dates(text: str, pub: date | None) -> dict:
    t = norm(text)
    res = {"publication": pub.isoformat() if pub else None, "entry_into_force": None,
           "entry_into_force_rule": None, "application": [], "key_date": None}
    m = re.search(r"shall enter into force on the (\w+) day following (?:that of )?its publication", t, re.I)
    if m:
        res["entry_into_force_rule"] = norm(m.group(0))
        n = ORDINALS.get(m.group(1).lower())
        if n and pub:
            res["entry_into_force"] = (pub + timedelta(days=n)).isoformat()
    elif re.search(r"shall enter into force on the day following", t, re.I) and pub:
        res["entry_into_force_rule"] = "day following publication"
        res["entry_into_force"] = (pub + timedelta(days=1)).isoformat()
    for s in split_sentences(t):
        # Seules les phrases des articles comptent : on écarte les notes d'annexe
        # ("For this product the MRL shall apply from ...") et les phrases démesurées.
        if (re.search(r"shall apply from", s, re.I) and "continue to apply" not in s
                and len(s) <= 300 and not re.search(r"\bthis product\b|\bthe MRL shall apply\b", s, re.I)):
            d = parse_word_date(s.split("shall apply from", 1)[-1])
            if d:
                res["application"].append({"date": d.isoformat(), "text": s[:400]})
    dates = [a["date"] for a in res["application"]]
    if dates:
        res["key_date"] = min(dates)
    else:
        res["key_date"] = res["entry_into_force"]
    return res


def parse_transitional(text: str) -> dict:
    t = norm(text)
    sentences = [s for s in split_sentences(t)
                 if re.search(r"continue to apply to (?:the |those |all )?products", s, re.I)
                 or re.search(r"as it stood before being amended by this Regulation shall continue", s, re.I)]
    if not sentences:
        return {"has_transitional": False, "text": None, "cutoff_date": None,
                "basis": None, "exceptions_text": None, "exceptions": []}
    s = sentences[0]
    after = s.split("before", 1)[-1] if "before" in s else s
    cutoff = parse_word_date(after)
    basis = "mis sur le marché" if re.search(r"placed on the market", s, re.I) else (
        "produits dans l'UE ou importés" if re.search(r"imported", s, re.I) else "autre formulation")
    exc_text = None
    exceptions = []
    m = re.search(r"\bexcept(?: for| in respect of)?\s+(.+?)\.?$", s, re.I)
    if m:
        exc_text = m.group(1).strip()
        for seg in re.split(r";|,?\s*\band for\b|,\s*(?=for\s)", exc_text):
            seg = re.sub(r"^for\s+", "", seg.strip(), flags=re.I)
            mm = re.search(r"(.+?)\s+in(?:\s+or\s+on)?\s+(.+)", seg.strip(), re.I)
            if mm:
                exceptions.append({"pesticide": mm.group(1).strip(" ,"), "products": mm.group(2).strip(" ,.")})
            elif seg.strip():
                exceptions.append({"pesticide": seg.strip(" ,."), "products": "tous produits"})
    txt = re.sub(r"^Article \d+\s+", "", " ".join(sentences))
    return {"has_transitional": True, "text": txt[:900],
            "cutoff_date": cutoff.isoformat() if cutoff else None, "basis": basis,
            "exceptions_text": exc_text, "exceptions": exceptions}


# ----------------------------------------------------------------------------------------------
# Considérants
# ----------------------------------------------------------------------------------------------

def recitals_text(text: str) -> str:
    t = text
    a = t.find("Whereas")
    b = t.find("HAS ADOPTED THIS REGULATION")
    if a >= 0 and b > a:
        return norm(t[a:b])
    return ""


def fruit_mentions(recitals: str, fruits: list[dict]) -> dict:
    out = {}
    sents = split_sentences(recitals)
    for f in fruits:
        rx = re.compile(f["name_regex"], re.I)
        hits = [s[:500] for s in sents if rx.search(s)]
        if hits:
            out[f["id"]] = hits[:4]
    return out


def approval_hints(recitals: str, pesticides: list[str]) -> dict:
    hints = {}
    sents = split_sentences(recitals)
    for p in pesticides:
        b = base_name(p)
        if not b:
            continue
        rel = [s for s in sents if b in s.lower()]
        flags = []
        for s in rel:
            sl = s.lower()
            if re.search(r"not renewed|non-renewal|not been renewed|was not approved|is not approved|no longer approved|withdrawn|expired", sl):
                flags.append("non_approved")
            elif re.search(r"approval .* (?:was|has been) renewed|renewing the approval|was approved|has been approved", sl):
                flags.append("approved")
            if re.search(r"import tolerance", sl):
                flags.append("import_tolerance")
            if re.search(r"limit of (?:determination|quantification)|\bLOQ\b|\bLOD\b", s):
                flags.append("lowered_to_loq")
            if re.search(r"codex", sl):
                flags.append("codex")
        hints[p] = sorted(set(flags))
    return hints


# ----------------------------------------------------------------------------------------------
# Point d'entrée
# ----------------------------------------------------------------------------------------------

def html_to_text(soup: BeautifulSoup) -> str:
    for br in soup.find_all("br"):
        br.replace_with("\n")
    return soup.get_text("\n")


def parse_act(html: str, fruits: list[dict], title: str = "") -> dict:
    soup = BeautifulSoup(html, "lxml")
    text = html_to_text(BeautifulSoup(html, "lxml"))
    if not title:
        tis = [norm(p.get_text(" ")) for p in soup.find_all(["p", "div"], class_=re.compile(r"doc-ti"))]
        title = " ".join(tis[:3])
    pub = parse_publication_date(text)
    blocks = parse_annex_tables(soup, fruits)

    pests = [x[:1].upper() + x[1:] for x in pesticides_from_title(title)]
    seen = {base_name(p) for p in pests}
    for b in blocks:
        for p in b["pesticides"]:
            if p and base_name(p) not in seen and plausible_name(p):
                pests.append(p)
                seen.add(base_name(p))

    rec = recitals_text(text)
    return {
        "title_en": title,
        "pesticides": pests,
        "annex_blocks": blocks,
        "annex_instructions": annex_instructions(text),
        "dates": parse_dates(text, pub),
        "transitional": parse_transitional(text),
        "recital_fruit_mentions": fruit_mentions(rec, fruits),
        "approval_hints": approval_hints(rec, pests),
        "text_length": len(text),
    }


def fruit_matrix(parsed: dict, fruits: list[dict]) -> dict:
    """Vue synthétique pesticide x fruit : {pesticide: {fruit_id: [{annex, code, product, value}]}}."""
    mat = {}
    for p in parsed["pesticides"]:
        bp = base_name(p)
        mat[p] = {}
        for b in parsed["annex_blocks"]:
            for col in b["pesticides"]:
                if base_name(col) != bp:
                    continue
                for fid, rows in b["rows"].items():
                    for r in rows:
                        v = r["values"].get(col, "")
                        inh = r["values"].get("_inherited", {}).get(col)
                        mat[p].setdefault(fid, []).append(
                            {"annex": b["annex"], "code": r["code"], "product": r["product"], "value": v,
                             "inherited_from": inh})
    return mat


def transitional_applies(trans: dict, pesticide: str, fruit: dict) -> bool | None:
    """True = les anciennes LMR restent applicables aux produits mis sur le marché avant la date butoir."""
    if not trans.get("has_transitional"):
        return False
    bp = base_name(pesticide)
    rx = re.compile(fruit["name_regex"], re.I)
    for e in trans.get("exceptions", []):
        if base_name(e["pesticide"]) == bp or bp in e["pesticide"].lower():
            if e["products"] == "tous produits" or rx.search(e["products"]):
                return False
    return True


if __name__ == "__main__":  # usage : python parse_act.py fichier.html
    import json
    import sys
    cfg = json.load(open(sys.argv[2] if len(sys.argv) > 2 else "config.json"))
    p = parse_act(open(sys.argv[1], encoding="utf-8").read(), cfg["fruits"])
    p["matrix"] = fruit_matrix(p, cfg["fruits"])
    p.pop("annex_blocks")
    print(json.dumps(p, indent=2, ensure_ascii=False, default=str))
