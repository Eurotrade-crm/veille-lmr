"""Alertes : issue GitHub (notification e-mail native de GitHub), e-mail SMTP optionnel, webhook optionnel, flux RSS."""
from __future__ import annotations

import os
import smtplib
import sys
from datetime import date
from email.mime.text import MIMEText
from email.utils import format_datetime
from datetime import datetime, timezone
from xml.sax.saxutils import escape

import requests


def _fr_date(iso: str | None) -> str:
    if not iso:
        return "non détectée"
    y, m, d = iso[:10].split("-")
    return f"{d}/{m}/{y}"


def _days_until(iso: str | None) -> str:
    if not iso:
        return ""
    n = (date.fromisoformat(iso[:10]) - date.today()).days
    return f" (dans {n} jours)" if n >= 0 else f" (depuis {-n} jours)"


def site_url() -> str:
    return os.environ.get("SITE_URL", "").rstrip("/")


def evolution(ch: dict | None) -> str:
    ch = ch or {}
    d = ch.get("direction")
    if d == "baisse":
        return f"⬇️ baisse ×{ch.get('factor'):g}" if ch.get("factor") else "⬇️ baisse"
    if d == "hausse":
        return f"⬆️ hausse ×{ch.get('factor'):g}" if ch.get("factor") else "⬆️ hausse"
    if d == "nouvelle":
        return "🆕 nouvelle LMR spécifique"
    if d == "inchangée":
        return "= inchangée"
    return "? avant inconnu"


def summary_markdown(r: dict, cfg: dict) -> str:
    labels = {f["id"]: f["label_fr"] for f in cfg["fruits"]}
    fruits_by_id = {f["id"]: f for f in cfg["fruits"]}
    d, t = r["dates"], r["transitional"]
    L = []
    L.append(f"**{r['title_fr'] or r['title_en']}**\n")
    L.append(f"Textes : [FR]({r['links']['fr']}) · [EN]({r['links']['en']}) · [PDF]({r['links']['pdf_fr']})"
             + (f" · [Tableau de bord]({site_url()}/#{r['celex']})" if site_url() else ""))
    L.append("\n### 0/ Pesticides concernés")
    L.append(", ".join(p["name"] for p in r["pesticides"]) or "_non détectés : vérifier le texte_")
    L.append("\n### 1/ Vos fruits")
    changed = [(p, fid, c) for p in r["pesticides"] for fid, c in p["fruits"].items() if c.get("changed", True)]
    same = [(p, fid) for p in r["pesticides"] for fid, c in p["fruits"].items() if not c.get("changed", True)]
    if changed:
        L.append("| Pesticide | Fruit | LMR avant (mg/kg) | Nouvelle LMR | Évolution | Transition |")
        L.append("|---|---|---|---|---|---|")
        for p, fid, c in changed:
            b = c.get("before")
            before = f"{b['value']} ({b['reg']})" if b else "—"
            val = c["new_value"] or "_cité dans les considérants_"
            if c["is_loq"]:
                val += " (LQ)"
            L.append(f"| {p['name']} | {labels[fid]} | {before} | {val} | {evolution(c.get('change'))} | "
                     f"{'oui' if c['transition_ok'] else '**NON**'} |")
    else:
        L.append("Aucune LMR ne change pour vos fruits.")
    if same:
        L.append(f"\n_{len(same)} LMR réécrites à l'identique pour vos fruits (non listées)._")
    L.append("\n### 2/ Dates")
    L.append(f"- Publication au JO : {_fr_date(d.get('publication'))}")
    L.append(f"- Entrée en vigueur : {_fr_date(d.get('entry_into_force'))}")
    if d.get("application"):
        for a in d["application"]:
            L.append(f"- Application : **{_fr_date(a['date'])}**{_days_until(a['date'])} — « {a['text'][:200]} »")
    else:
        L.append(f"- Application : dès l'entrée en vigueur{_days_until(d.get('entry_into_force'))}")
    L.append("\n### 3/ Produits mis sur le marché avant la date d'application")
    if t["has_transitional"]:
        L.append(f"Oui, l'ancienne réglementation continue de s'appliquer aux produits {t['basis']} avant le "
                 f"**{_fr_date(t['cutoff_date'])}**.")
        if t.get("exceptions_text"):
            L.append(f"\n⚠️ **Sauf** : {t['exceptions_text']}")
        L.append(f"\n> {t['text']}")
    else:
        L.append("**Aucune disposition transitoire détectée** : les nouvelles LMR s'appliquent à tous les produits "
                 "à partir de la date d'application.")
    L.append("\n### 4/ Statut d'approbation dans l'UE")
    for p in r["pesticides"]:
        s = p["eu_status"]
        extra = f" (expiration : {_fr_date(s.get('expiry_date'))})" if s.get("expiry_date") else ""
        L.append(f"- **{p['name']}** : {s.get('label')}{extra}")
    if r.get("parse_warnings"):
        L.append("\n### ⚠️ À vérifier manuellement")
        L += [f"- {w}" for w in r["parse_warnings"]]
    L.append("\n_Analyse automatique : à confirmer avec le texte officiel publié au JO._")
    if cfg.get("github_mentions"):
        L.append("\ncc " + " ".join("@" + u for u in cfg["github_mentions"]))
    return "\n".join(L)


def _title(r: dict, cfg: dict) -> str:
    labels = {f["id"]: f["label_fr"] for f in cfg["fruits"]}
    pests = ", ".join(p["name"] for p in r["pesticides"][:4]) + ("…" if len(r["pesticides"]) > 4 else "")
    if r["impacted_fruits"]:
        fr = ", ".join(labels[f] for f in r["impacted_fruits"][:5])
        drops = [c.get("change", {}) for p in r["pesticides"] for c in p["fruits"].values()
                 if c.get("changed", True) and c.get("change", {}).get("direction") == "baisse"]
        big = max((c.get("factor") or 0 for c in drops), default=0)
        tag = f" – baisse jusqu'à ×{big:g}" if big else ""
        return f"⚠️ LMR {r['ref']} – {pests} – concerne : {fr}{tag}"
    return f"LMR {r['ref']} – {pests} – aucune LMR modifiée sur vos fruits"


# --- canaux -----------------------------------------------------------------------------------

def github_issue(title: str, body: str, labels: list[str]) -> None:
    tok, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not (tok and repo):
        print(f"[issue non créée – pas de GITHUB_TOKEN] {title}", file=sys.stderr)
        return
    h = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"}
    url = f"https://api.github.com/repos/{repo}/issues"
    r = requests.post(url, headers=h, json={"title": title, "body": body, "labels": labels}, timeout=30)
    if r.status_code == 422:  # libellés absents : on réessaie sans
        r = requests.post(url, headers=h, json={"title": title, "body": body}, timeout=30)
    print(f"Issue GitHub : HTTP {r.status_code}", file=sys.stderr)


def email(subject: str, body: str) -> None:
    host, to = os.environ.get("SMTP_HOST"), os.environ.get("ALERT_EMAIL_TO")
    if not (host and to):
        return
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = subject, os.environ.get("SMTP_FROM", os.environ.get("SMTP_USER", "")), to
    with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", "587")), timeout=30) as s:
        s.starttls()
        if os.environ.get("SMTP_USER"):
            s.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
        s.sendmail(msg["From"], [x.strip() for x in to.split(",")], msg.as_string())
    print("E-mail envoyé", file=sys.stderr)


def webhook(text: str) -> None:
    url = os.environ.get("WEBHOOK_URL")
    if url:
        requests.post(url, json={"text": text}, timeout=30)


def alert(r: dict, cfg: dict) -> None:
    title, body = _title(r, cfg), summary_markdown(r, cfg)
    labels = ["nouvel-amendement"] + (["impact-fruits"] if r["impacted_fruits"] else [])
    for fn in (lambda: github_issue(title, body, labels), lambda: email(title, body),
               lambda: webhook(f"{title}\n{r['links']['fr']}")):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            print(f"Alerte en échec : {e}", file=sys.stderr)


def first_run_summary(total: int, recent: list[dict], cfg: dict) -> None:
    body = (f"Première exécution : {total} règlements modifiant le Règlement (CE) n° 396/2005 depuis "
            f"{cfg['start_date']} ont été analysés et sont consultables sur le tableau de bord"
            + (f" ({site_url()})" if site_url() else "") + ".\n\nSeuls les actes publiés récemment "
            f"({len(recent)}) font l'objet d'une alerte individuelle. Les prochaines publications déclencheront "
            "une alerte automatiquement.")
    try:
        github_issue("✅ Veille LMR initialisée", body, ["veille"])
    except Exception as e:  # noqa: BLE001
        print(e, file=sys.stderr)


def error_alert(errors: list[str], cfg: dict) -> None:
    body = "La veille n'a pas pu s'exécuter correctement :\n\n" + "\n".join(f"- `{e}`" for e in errors[:20])
    body += "\n\nVérifiez l'onglet Actions. Si l'erreur persiste plusieurs jours, la source (Cellar/EUR-Lex) a peut-être changé."
    tok, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if tok and repo:  # pas de doublon : une seule issue d'erreur ouverte à la fois
        h = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"}
        r = requests.get(f"https://api.github.com/repos/{repo}/issues", headers=h,
                         params={"state": "open", "labels": "erreur-veille"}, timeout=30)
        if r.ok and r.json():
            requests.post(r.json()[0]["comments_url"], headers=h, json={"body": body}, timeout=30)
            return
    github_issue("❌ Veille LMR : erreur d'exécution", body, ["erreur-veille"])


# --- RSS --------------------------------------------------------------------------------------

def rss(acts: list[dict], cfg: dict) -> str:
    base = site_url() or "https://example.org"
    items = []
    for r in acts:
        pub = r.get("dates", {}).get("publication") or r.get("adoption_date") or "2024-01-01"
        dt = datetime.fromisoformat(pub[:10]).replace(tzinfo=timezone.utc)
        items.append(
            f"<item><title>{escape(_title(r, cfg))}</title><link>{escape(base + '/#' + r['celex'])}</link>"
            f"<guid isPermaLink=\"false\">{r['celex']}</guid><pubDate>{format_datetime(dt)}</pubDate>"
            f"<description>{escape(summary_markdown(r, cfg))}</description></item>")
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><rss version=\"2.0\"><channel>"
            "<title>Veille LMR – Règlement (CE) 396/2005</title>"
            f"<link>{escape(base)}</link><description>Amendements des LMR pesticides et impact sur les fruits suivis"
            "</description>" + "".join(items) + "</channel></rss>")
