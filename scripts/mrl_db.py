"""Historique officiel des LMR (base de données pesticides de l'UE, DG SANTE).

Télécharge l'export complet (NDJSON, ~370 Mo, toutes les versions de toutes les LMR) et ne garde que
les lignes des codes produits suivis. Sert à retrouver la LMR en vigueur AVANT chaque amendement.
"""
from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from datetime import date

import requests

DOWNLOAD = ("https://api.datalake.sante.service.ec.europa.eu/sante/pesticides/"
            "pesticide-residues-mrls-download?language_code=EN&format=json&api-version=v3.0")
KEEP = ("pesticide_residue_id", "pesticide_residue_name", "product_code", "product_name", "mrl_value",
        "regulation_number", "application_date", "applicability_text", "included_in_annex")


def _d(s: str | None) -> str:
    m = re.match(r"(\d{2})/(\d{2})/(\d{4})", s or "")
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else ""


def residue_base(name: str) -> str:
    s = re.sub(r"\((?:F|R|A|L|\+|\*)\)", "", name or "")
    s = re.split(r"\s*\(|\s+expressed\s+as|\s+sum\s+of", s.strip())[0]
    return re.sub(r"\s+", " ", s).strip().lower()


def to_float(v: str | None) -> float | None:
    m = re.search(r"\d+(?:[.,]\d+)?", v or "")
    return float(m.group(0).replace(",", ".")) if m else None


class MrlDB:
    def __init__(self, rows: list[dict]):
        self.rows = rows
        self.by_base: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            r["app"] = _d(r.get("application_date"))
            self.by_base[residue_base(r["pesticide_residue_name"])].append(r)

    @classmethod
    def download(cls, codes: set[str], session: requests.Session | None = None) -> "MrlDB":
        s = session or requests.Session()
        keep, n = [], 0
        markers = [f'"product_code":"{c}"'.encode() for c in codes]
        with s.get(DOWNLOAD, stream=True, timeout=600) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                n += 1
                if not line or not any(m in line for m in markers):
                    continue
                o = json.loads(line)
                if o.get("product_code") in codes:
                    keep.append({k: o.get(k) for k in KEEP})
        print(f"Base LMR UE : {n} lignes lues, {len(keep)} retenues pour les fruits suivis", file=sys.stderr)
        if not keep:
            raise RuntimeError("Export LMR vide ou format inattendu")
        return cls(keep)

    # ------------------------------------------------------------------------------------------
    @staticmethod
    def _reg_rx(ref: str) -> re.Pattern:
        m = re.search(r"(\d{4})/(\d+)", ref)
        return re.compile(rf"(?<![\d/]){m.group(1)}/{int(m.group(2))}(?!\d)") if m else re.compile(r"$^")

    def residues_for(self, pesticide: str, ref: str) -> list[str]:
        """Noms de base des résidus de la base UE correspondant au pesticide de l'amendement."""
        from parse_act import base_name
        b = base_name(pesticide)
        rx = self._reg_rx(ref)
        touched = {k for k, rows in self.by_base.items() if any(rx.search(r["regulation_number"] or "") for r in rows)}
        for pool in (touched, set(self.by_base)):
            exact = [k for k in pool if k == b]
            if exact:
                return exact
        near = [k for k in touched if k.startswith(b) or b.startswith(k)]
        return near[:3]

    def compare(self, pesticide: str, ref: str, code: str, key_date: str | None) -> dict | None:
        rx = self._reg_rx(ref)
        rows = [r for k in self.residues_for(pesticide, ref) for r in self.by_base[k] if r["product_code"] == code]
        if not rows:
            return None
        rows = [r for r in rows if not (r["regulation_number"] or "").startswith("PLAN/")]  # projets non adoptés
        this = [r for r in rows if rx.search(r["regulation_number"] or "")]
        others = [r for r in rows if r not in this]
        if this:
            app = min(r["app"] for r in this if r["app"]) if any(r["app"] for r in this) else (key_date or "")
            prior = [r for r in others if r["app"] and r["app"] < app] or [r for r in others if r["app"] and r["app"] <= app]
        else:
            ref_day = date.today().isoformat()
            prior = [r for r in others if r["app"] and r["app"] <= ref_day and r["applicability_text"] == "Applicable"] \
                or [r for r in others if r["app"] and r["app"] <= ref_day]
        before = max(prior, key=lambda r: r["app"]) if prior else None
        after = max(this, key=lambda r: r["app"]) if this else None
        return {
            "before": _slim(before),
            "after_db": _slim(after),
            "in_db": bool(this),
        }


def _slim(r: dict | None) -> dict | None:
    if not r:
        return None
    return {"value": r["mrl_value"], "reg": (r["regulation_number"] or "").strip(), "from": r["app"],
            "annex": r.get("included_in_annex")}


def change(before: str | None, after: str | None) -> dict:
    b, a = to_float(before), to_float(after)
    if b is None or a is None:
        return {"direction": "inconnu"}
    if abs(a - b) < 1e-12:
        return {"direction": "inchangée", "factor": 1}
    if a < b:
        return {"direction": "baisse", "factor": round(b / a, 1) if a else None}
    return {"direction": "hausse", "factor": round(a / b, 1) if b else None}
