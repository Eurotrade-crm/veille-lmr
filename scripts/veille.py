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
                if not re.match(r"^3\d{4}R\d{4}", celex):  # règlements uniquement (pas les rectificatifs 'R(01)')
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

_AS_CACHE: list[dict] | None = None


def active_substances() -> list[dict]:
    global _AS_CACHE
    if _AS_CACHE is not None:
        return _AS_CACHE
    out, url = [], f"{SANTE_AS}?format=json&api-version=v3.0"
    params = None
    for _ in range(50):
        r = S.get(url, params=params, timeout=120)
        r.raise_for_status()
        j = r.json()
        out.extend(j.get("value", []))
        url = j.get("nextLink")
        if not url:
            break
    _AS_CACHE = out
    log(f"Base UE : {len(out)} substances actives")
    return out


STATUS_FR = {"approved": "Approuvée", "not approved": "Non approuvée", "pending": "En cours d'évaluation"}


def eu_status(pesticide: str) -> dict:
    b = base_name(pesticide)
    try:
        subs = active_substances()
    except Exception as e:  # noqa: BLE001
        return {"status": "inconnu", "label": "Base UE indisponible", "error": str(e)}
    cands = [s for s in subs if (s.get("substance_name") or "").lower().strip() == b]
    if not cands:
        cands = [s for s in subs if (s.get("substance_name") or "").lower().startswith(b)]
    if not cands:
        cands = [s for s in subs if b and b in (s.get("pesticide_residue_linked") or "").lower()]
    if not cands:
        return {"status": "inconnu", "label": "Non trouvée dans la base UE (peut ne pas être une substance active)"}
    # privilégier une entrée approuvée s'il en existe (variantes / isomères)
    cands.sort(key=lambda s: (s.get("substance_status") or "") != "Approved")
    s = cands[0]
    st = (s.get("substance_status") or "").strip()
    return {
        "status": st.lower() or "inconnu",
        "label": STATUS_FR.get(st.lower(), st or "Inconnu"),
        "substance": s.get("substance_name"),
        "approval_date": s.get("approval_date"),
        "expiry_date": s.get("expiry_date"),
        "category": s.get("substance_category"),
        "candidate_for_substitution": s.get("candidate_for_substitution"),
        "mrl_page": s.get("pest_res_mrl_webpage"),
        "others": [c.get("substance_name") for c in cands[1:6]],
    }


# ----------------------------------------------------------------------------------------------
# 4. Construction de l'enregistrement
# ----------------------------------------------------------------------------------------------

def celex_to_ref(celex: str) -> str:
    m = re.match(r"3(\d{4})R(\d{4})", celex)
    return f"(UE) {m.group(1)}/{int(m.group(2))}" if m else celex


def is_loq(v: str) -> bool:
    return "(*)" in (v or "")


def build_record(meta: dict, html: str, history: dict) -> dict:
    fruits = CFG["fruits"]
    parsed = parse_act(html, fruits, meta.get("title_en", ""))
    matrix = fruit_matrix(parsed, fruits)
    if not parsed["dates"]["entry_into_force"] and meta.get("eif_meta"):
        parsed["dates"]["entry_into_force"] = meta["eif_meta"]
        if not parsed["dates"]["key_date"]:
            parsed["dates"]["key_date"] = meta["eif_meta"]

    pesticides = []
    impacted_fruits = set()
    for p in parsed["pesticides"]:
        st = eu_status(p)
        hints = parsed["approval_hints"].get(p, [])
        if st.get("status") == "inconnu" and "non_approved" in hints:
            st.update({"status": "not approved", "label": "Non approuvée (d'après les considérants)"})
        elif st.get("status") == "inconnu" and "approved" in hints:
            st.update({"status": "approved", "label": "Approuvée (d'après les considérants)"})
        cells = {}
        for f in fruits:
            rows = matrix.get(p, {}).get(f["id"], [])
            mentioned = f["id"] in parsed["recital_fruit_mentions"] and any(
                base_name(p) in s.lower() for s in parsed["recital_fruit_mentions"][f["id"]])
            if not rows and not mentioned:
                continue
            prev = history.get(f"{base_name(p)}|{f['id']}")
            if prev and prev.get("ref") == celex_to_ref(meta["celex"]):
                prev = None  # retraitement du même acte : pas de comparaison avec lui-même
            new_val = rows[0]["value"] if rows else None
            cells[f["id"]] = {
                "rows": rows,
                "new_value": new_val,
                "is_loq": any(is_loq(r["value"]) for r in rows),
                "mentioned_in_recitals": mentioned,
                "previous_known": prev,
                "transition_ok": transitional_applies(parsed["transitional"], p, f),
            }
            impacted_fruits.add(f["id"])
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
    args = ap.parse_args()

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
    for celex in todo:  # ordre chronologique -> l'historique des LMR se construit correctement
        log(f"Traitement {celex}")
        try:
            html = Path(args.html).read_text(encoding="utf-8") if args.html else fetch_html(celex)
            rec = build_record(metas[celex], html, history)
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
