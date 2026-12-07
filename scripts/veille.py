"""Veille LMR - détecte les nouveaux règlements modifiant le Règlement (CE) n° 396/2005,
les analyse pour les fruits suivis et met à jour public/data.json, public/feed.xml + alertes.

Usage :
  python scripts/veille.py                     # exécution normale (GitHub Actions)
  python scripts/veille.py --celex 32026R0215  # (re)traiter un acte précis
  python scripts/veille.py --reprocess-all     # tout réanalyser (après modification du parseur ou des fruits)
  python scripts/veille.py --no-alerts         # sans alertes
  python scripts/veille.py --html fichier.html --celex 32026R0215  # analyser un fichier local
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent))
from parse_act import base_name, fruit_matrix, parse_act, transitional_applies  # noqa: E402
import notify  # noqa: E402
from mrl_db import MrlDB, change  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "public" / "data.json"
FEED = ROOT / "public" / "feed.xml"
MANUAL = ROOT / "data" / "manual_celex.txt"
OVERRIDES = ROOT / "data" / "overrides.json"
CFG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))

UA = {"User-Agent": "veille-lmr/1.0 (+https://github.com; suivi reglementaire LMR)"}
SPARQL = "https://publications.europa.eu/webapi/rdf/sparql"
SANTE_AS = "https://api.datalake.sante.service.ec.europa.eu/sante/pesticides/active-substances"

S = requests.Session()
S.headers.update(UA)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ----------------------------------------------------------------------------------------------
# 1. Découverte des actes modificatifs (Cellar SPARQL)
# ----------------------------------------------------------------------------------------------

def _q(link_base: str) -> str:
    return f"""
PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>
PREFIX owl: <http://www.w3.org/2002/07/owl#>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
SELECT DISTINCT ?celex ?date ?eif ?title_fr ?title_en WHERE {{
  {link_base}
  VALUES ?rel {{ cdm:resource_legal_amends_resource_legal cdm:resource_legal_corrects_resource_legal }}
  ?act ?rel ?base .
  ?act cdm:resource_legal_id_celex ?celex .
  ?act cdm:work_date_document ?date .
  FILTER(?date >= "{CFG['start_date']}"^^xsd:date)
  OPTIONAL {{ ?act cdm:resource_legal_date_entry-into-force ?eif . }}
  OPTIONAL {{ ?e1 cdm:expression_belongs_to_work ?act ;
              cdm:expression_uses_language <http://publications.europa.eu/resource/authority/language/FRA> ;
              cdm:expression_title ?title_fr . }}
  OPTIONAL {{ ?e2 cdm:expression_belongs_to_work ?act ;
              cdm:expression_uses_language <http://publications.europa.eu/resource/authority/language/ENG> ;
              cdm:expression_title ?title_en . }}
}} ORDER BY DESC(?date)
"""


def discover() -> list[dict]:
    base = CFG["base_celex"]
    variants = [
        f"?base owl:sameAs <http://publications.europa.eu/resource/celex/{base}> .",
        f'?base cdm:resource_legal_id_celex "{base}"^^xsd:string .',
    ]
    last_err = None
    for v in variants:
        try:
            r = S.get(SPARQL, params={"query": _q(v), "format": "application/sparql-results+json"}, timeout=120)
            r.raise_for_status()
            rows = r.json()["results"]["bindings"]
            if not rows:
                continue
            acts = {}
            for b in rows:
                celex = b["celex"]["value"]
                if not re.fullmatch(r"3\d{4}R\d{4}", celex):  # règlements uniquement (pas les rectificatifs 'R(01)')
                    continue
                a = acts.setdefault(celex, {"celex": celex})
                a["adoption_date"] = b["date"]["value"][:10]
                if "eif" in b:
                    a["eif_meta"] = b["eif"]["value"][:10]
                if "title_fr" in b:
                    a["title_fr"] = b["title_fr"]["value"]
                if "title_en" in b:
                    a["title_en"] = b["title_en"]["value"]
            log(f"SPARQL : {len(acts)} actes trouvés")
            return list(acts.values())
        except Exception as e:  # noqa: BLE001
            last_err = e
            log("SPARQL variante en échec :", e)
    raise RuntimeError(f"Découverte SPARQL impossible : {last_err}")


# ----------------------------------------------------------------------------------------------
# 2. Récupération du texte (Cellar, repli EUR-Lex)
# ----------------------------------------------------------------------------------------------

def fetch_html(celex: str) -> str:
    tries = [
        ("cellar", f"https://publications.europa.eu/resource/celex/{celex}",
         {"Accept": "application/xhtml+xml, text/html;q=0.9", "Accept-Language": "eng"}),
        ("eurlex", f"https://eur-lex.europa.eu/legal-content/EN/TXT/HTML/?uri=CELEX:{celex}", {}),
    ]
    for name, url, h in tries:
        try:
            r = S.get(url, headers=h, timeout=120, allow_redirects=True)
            if r.status_code != 200:
                log(f"  {name}: HTTP {r.status_code}")
                continue
            ctype = r.headers.get("Content-Type", "")
            if "zip" in ctype or r.content[:2] == b"PK":
                z = zipfile.ZipFile(io.BytesIO(r.content))
                htmls = [n for n in z.namelist() if n.lower().endswith((".html", ".xhtml", ".htm"))]
                if not htmls:
                    continue
                biggest = max(htmls, key=lambda n: z.getinfo(n).file_size)
                txt = z.read(biggest).decode("utf-8", "replace")
            else:
                txt = r.content.decode(r.encoding or "utf-8", "replace")
            if "396/2005" in txt and len(txt) > 3000:
                return txt
            log(f"  {name}: contenu inattendu ({len(txt)} caractères)")
        except Exception as e:  # noqa: BLE001
            log(f"  {name}: {e}")
        time.sleep(2)
    raise RuntimeError(f"Texte introuvable pour {celex}")


# ----------------------------------------------------------------------------------------------
# 3. Statut d'approbation UE (base de données pesticides de l'UE - DG SANTE)
# ----------------------------------------------------------------------------------------------

_AS_CACHE: dict[str, list[dict]] = {}


def _query_substance(name: str) -> list[dict]:
    key = name.lower()
    if key not in _AS_CACHE:
        r = S.get(SANTE_AS, params={"format": "json", "api-version": "v3.0", "substance_name": name}, timeout=60)
        r.raise_for_status()
        _AS_CACHE[key] = r.json().get("value", [])
        time.sleep(0.5)
    return _AS_CACHE[key]


def _iso(d: str | None) -> str | None:
    m = re.match(r"(\d{2})/(\d{2})/(\d{4})", d or "")
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else d


STATUS_FR = {"approved": "Approuvée", "not approved": "Non approuvée", "pending": "En cours d'évaluation"}


def eu_status(pesticide: str) -> dict:
    b = base_name(pesticide)
    if not b:
        return {"status": "inconnu", "label": "Inconnu"}
    variants = [b[:1].upper() + b[1:], b, b.title()]
    cands, err = [], None
    for v in dict.fromkeys(variants):
        try:
            cands = _query_substance(v)
        except Exception as e:  # noqa: BLE001
            err = e
            continue
        if cands:
            break
    if not cands:
        if err:
            return {"status": "inconnu", "label": "Base UE indisponible", "error": str(err)[:300]}
        return {"status": "inconnu", "label": "Non trouvée dans la base UE (peut ne pas être une substance active)"}
    cands = sorted(cands, key=lambda s: (s.get("substance_status") or "") != "Approved")
    s = cands[0]
    st = (s.get("substance_status") or "").strip()
    return {
        "status": st.lower() or "inconnu",
        "label": STATUS_FR.get(st.lower(), st or "Inconnu"),
        "substance": s.get("substance_name"),
        "approval_date": _iso(s.get("approval_date")),
        "expiry_date": _iso(s.get("expiry_date")),
        "category": s.get("substance_category"),
        "candidate_for_substitution": s.get("candidate_for_substitution"),
        "mrl_page": s.get("pest_res_mrl_webpage"),
        "substance_id": s.get("substance_id") or s.get("as_id") or s.get("id"),
    }


# ----------------------------------------------------------------------------------------------
# 4. Construction de l'enregistrement
# ----------------------------------------------------------------------------------------------

def celex_to_ref(celex: str) -> str:
    m = re.match(r"3(\d{4})R(\d{4})", celex)
    return f"(UE) {m.group(1)}/{int(m.group(2))}" if m else celex


def is_loq(v: str) -> bool:
    return bool(re.search(r"\(\s*\*|\d\*", v or ""))


def build_record(meta: dict, html: str, history: dict, mrl_db: MrlDB | None = None) -> dict:
    fruits = CFG["fruits"]
    parsed = parse_act(html, fruits, meta.get("title_en", ""))
    matrix = fruit_matrix(parsed, fruits)
    if not parsed["dates"]["entry_into_force"] and meta.get("eif_meta"):
        parsed["dates"]["entry_into_force"] = meta["eif_meta"]
        if not parsed["dates"]["key_date"]:
            parsed["dates"]["key_date"] = meta["eif_meta"]

    pesticides = []
    impacted_fruits, listed_fruits = set(), set()
    for p in parsed["pesticides"]:
        st = eu_status(p)
        hints = parsed["approval_hints"].get(p, [])
        if st.get("status") == "inconnu" and "non_approved" in hints:
            st.update({"status": "not approved", "label": "Non approuvée (d'après les considérants)"})
        elif st.get("status") == "inconnu" and "approved" in hints:
            st.update({"status": "approved", "label": "Approuvée (d'après les considérants)"})
        cells = {}
        ref = celex_to_ref(meta["celex"])
        for f in fruits:
            rows = matrix.get(p, {}).get(f["id"], [])
            mentioned = f["id"] in parsed["recital_fruit_mentions"] and any(
                base_name(p) in s.lower() for s in parsed["recital_fruit_mentions"][f["id"]])
            # --- comparaison avec la base officielle des LMR (valeur AVANT l'amendement)
            comps = []
            if mrl_db is not None:
                codes = [r["code"] for r in rows] or f["codes"]
                for code in dict.fromkeys(codes):
                    c = mrl_db.compare(p, ref, code, parsed["dates"].get("key_date"))
                    if not c:
                        continue
                    act_row = next((r for r in rows if r["code"] == code), None)
                    new_v = act_row["value"] if act_row and re.search(r"\d", act_row["value"] or "") else None
                    new_v = new_v or (c["after_db"] or {}).get("value")
                    if new_v is None:
                        continue
                    before_v = (c["before"] or {}).get("value")
                    ch = change(before_v, new_v) if c["before"] else {
                        "direction": "inconnu", "reason": "valeur antérieure absente de l'historique de la base UE"}
                    comps.append({"code": code, "product": act_row["product"] if act_row else code,
                                  "new": new_v, "before": c["before"], "change": ch, "in_db": c["in_db"]})
            if not rows and not mentioned and not comps:
                continue
            if mrl_db is not None and not comps and not rows:
                continue  # simple mention dans les considérants, sans LMR pour ce fruit
            prev = history.get(f"{base_name(p)}|{f['id']}")
            if prev and prev.get("ref") == ref:
                prev = None  # retraitement du même acte : pas de comparaison avec lui-même
            main = comps[0] if comps else None
            new_val = (main["new"] if main else None) or next((r["value"] for r in rows if re.search(r"\d", r["value"] or "")), None)
            if comps:
                dirs = [c["change"]["direction"] for c in comps]
                changed = any(d in ("baisse", "hausse", "nouvelle", "inconnu") for d in dirs)
            else:
                changed = mrl_db is None or bool(rows)  # pas de comparaison possible : prudence
            cells[f["id"]] = {
                "rows": rows,
                "new_value": new_val,
                "before": main["before"] if main else None,
                "change": main["change"] if main else {"direction": "inconnu"},
                "comparisons": comps,
                "changed": changed,
                "is_loq": any(is_loq(r["value"]) for r in rows) or bool(main and is_loq(main["new"])),
                "mentioned_in_recitals": mentioned,
                "previous_known": prev,
                "transition_ok": transitional_applies(parsed["transitional"], p, f),
            }
            if changed:
                impacted_fruits.add(f["id"])
            listed_fruits.add(f["id"])
        pesticides.append({"name": p, "eu_status": st,
                           "recital_hints": parsed["approval_hints"].get(p, []), "fruits": cells})

    d = parsed["dates"]
    ref = celex_to_ref(meta["celex"])
    return {
        "celex": meta["celex"],
        "ref": ref,
        "title_fr": meta.get("title_fr") or "",
        "title_en": meta.get("title_en") or parsed["title_en"],
        "adoption_date": meta.get("adoption_date"),
        "dates": d,
        "transitional": parsed["transitional"],
        "pesticides": pesticides,
        "impacted_fruits": sorted(impacted_fruits),
        "listed_fruits": sorted(listed_fruits),
        "mrl_comparison": mrl_db is not None,
        "recital_fruit_mentions": parsed["recital_fruit_mentions"],
        "annex_instructions": parsed["annex_instructions"],
        "links": {
            "fr": f"https://eur-lex.europa.eu/legal-content/FR/TXT/?uri=CELEX:{meta['celex']}",
            "en": f"https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:{meta['celex']}",
            "pdf_fr": f"https://eur-lex.europa.eu/legal-content/FR/TXT/PDF/?uri=CELEX:{meta['celex']}",
        },
        "parse_warnings": warnings_for(parsed),
        "processed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def warnings_for(parsed: dict) -> list[str]:
    w = []
    if not parsed["pesticides"]:
        w.append("Aucun pesticide identifié automatiquement : vérifier le texte.")
    if not parsed["annex_blocks"]:
        w.append("Aucun tableau d'annexe lu : les LMR par fruit doivent être vérifiées dans le texte.")
    if not parsed["dates"]["key_date"]:
        w.append("Date d'application non détectée.")
    return w


def update_history(history: dict, rec: dict) -> None:
    """Mémorise la dernière LMR connue pour chaque couple pesticide|fruit (pour comparer au prochain amendement)."""
    for p in rec["pesticides"]:
        for fid, c in p["fruits"].items():
            if c["new_value"] is not None:
                history[f"{base_name(p['name'])}|{fid}"] = {
                    "value": c["new_value"], "ref": rec["ref"], "from": rec["dates"].get("key_date")}


# ----------------------------------------------------------------------------------------------
# 5. Programme principal
# ----------------------------------------------------------------------------------------------

def load_data() -> dict:
    if DATA.exists():
        return json.loads(DATA.read_text(encoding="utf-8"))
    return {"acts": [], "history": {}}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--celex", default="")
    ap.add_argument("--html", default="")
    ap.add_argument("--reprocess-all", action="store_true")
    ap.add_argument("--no-alerts", action="store_true")
    ap.add_argument("--test-alert", action="store_true", help="envoie une seule alerte de test, sans rien modifier")
    args = ap.parse_args()

    if args.test_alert:
        acts = load_data()["acts"]
        if not acts:
            log("Aucune donnée pour construire l'alerte de test")
            return 1
        acts = sorted(acts, key=lambda a: (bool(a.get("impacted_fruits")), (a.get("dates") or {}).get("publication") or ""), reverse=True)
        notify.alert(acts[0], CFG, test=True)
        return 0

    data = load_data()
    first_run = not data["acts"]
    known = {a["celex"]: a for a in data["acts"]}
    status = {"last_run": datetime.now(timezone.utc).isoformat(timespec="seconds"), "ok": True, "errors": []}

    # -- liste des actes à traiter
    metas: dict[str, dict] = {}
    if args.html:
        metas[args.celex] = {"celex": args.celex}
    else:
        try:
            for m in discover():
                metas[m["celex"]] = m
        except Exception as e:  # noqa: BLE001
            status["ok"] = False
            status["errors"].append(str(e))
            log(e)
        if MANUAL.exists():
            for line in MANUAL.read_text().splitlines():
                c = line.split("#")[0].strip()
                if c:
                    metas.setdefault(c, {"celex": c})
        if args.celex:
            for c in args.celex.replace(",", " ").split():
                metas.setdefault(c, {"celex": c})

    if args.reprocess_all:
        todo = sorted(set(metas) | set(known))
        data["history"] = {}
    else:
        todo = sorted(c for c in metas if c not in known or c in args.celex.split())
    for c in todo:
        metas.setdefault(c, {"celex": c, **{k: known.get(c, {}).get(k) for k in ("title_fr", "title_en", "adoption_date")}})

    new_records = []
    history = data.get("history", {})
    mrl_db = None
    if todo:
        try:
            mrl_db = MrlDB.download({c for f in CFG["fruits"] for c in f["codes"]}, S)
        except Exception as e:  # noqa: BLE001
            status["errors"].append(f"Base LMR UE indisponible (pas de comparaison avant/après) : {e}")
            log(e)
    for celex in todo:  # ordre chronologique -> l'historique des LMR se construit correctement
        log(f"Traitement {celex}")
        try:
            html = Path(args.html).read_text(encoding="utf-8") if args.html else fetch_html(celex)
            rec = build_record(metas[celex], html, history, mrl_db)
            update_history(history, rec)
            is_new = celex not in known
            known[celex] = rec
            if is_new:
                new_records.append(rec)
        except Exception as e:  # noqa: BLE001
            status["errors"].append(f"{celex}: {e}")
            log(f"  ERREUR {celex}: {e}")
        time.sleep(1.5)

    # -- notes manuelles
    if OVERRIDES.exists():
        ov = json.loads(OVERRIDES.read_text(encoding="utf-8"))
        for c, extra in ov.items():
            if c in known:
                known[c]["notes"] = extra

    acts = sorted(known.values(), key=lambda a: (a.get("dates", {}).get("publication") or a.get("adoption_date") or ""), reverse=True)
    data = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "fruits": [{"id": f["id"], "label": f["label_fr"], "codes": f["codes"]} for f in CFG["fruits"]],
        "status": status,
        "acts": acts,
        "history": history,
    }
    DATA.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    FEED.write_text(notify.rss(acts[:40], CFG), encoding="utf-8")
    log(f"{len(new_records)} nouvel(s) acte(s) ; {len(acts)} au total")

    if not args.no_alerts:
        cutoff = (date.today() - timedelta(days=CFG.get("alert_max_age_days", 45))).isoformat()
        recent = [r for r in new_records if (r["dates"].get("publication") or r.get("adoption_date") or "") >= cutoff]
        if first_run and len(new_records) > len(recent):
            notify.first_run_summary(len(acts), recent, CFG)
        for r in recent:
            notify.alert(r, CFG)
        if not status["ok"] or (status["errors"] and not new_records and len(status["errors"]) >= 3):
            notify.error_alert(status["errors"], CFG)
    return 0


if __name__ == "__main__":
    sys.exit(main())
