"""Alertes : issue GitHub (notification e-mail native de GitHub), e-mail SMTP optionnel, webhook optionnel, flux RSS."""
from __future__ import annotations

import os
import re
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
        return "not detected"
    y, m, d = iso[:10].split("-")
    return f"{d}/{m}/{y}"


def _days_until(iso: str | None) -> str:
    if not iso:
        return ""
    n = (date.fromisoformat(iso[:10]) - date.today()).days
    return f" (in {n} days)" if n >= 0 else f" ({-n} days ago)"


def site_url() -> str:
    return os.environ.get("SITE_URL", "").rstrip("/")


STATUS_EN = {"approved": "Approved", "not approved": "Not approved", "pending": "Pending"}


def fmt_v(v: str | None) -> str:
    m = re.search(r"\d+(?:[.,]\d+)?", v or "")
    return (m.group(0).replace(",", ".") + ("*" if "*" in (v or "") else "")) if m else ""


def evolution(ch: dict | None) -> str:
    d = (ch or {}).get("direction")
    return {"baisse": "⬇️ decrease", "hausse": "⬆️ increase", "inchangée": "= unchanged"}.get(d, "? previous value unknown")


def summary_markdown(r: dict, cfg: dict) -> str:
    labels = {f["id"]: f.get("label_en") or f["label_fr"] for f in cfg["fruits"]}
    d, t = r["dates"], r["transitional"]
    L = []
    L.append(f"**{r['title_en'] or r['title_fr']}**\n")
    L.append(f"Texts: [EN]({r['links']['en']}) · [FR]({r['links']['fr']}) · [PDF]({r['links']['pdf_fr']})"
             + (f" · [Dashboard]({site_url()}/#{r['celex']})" if site_url() else ""))
    L.append("\n### 0/ Pesticides concerned")
    L.append(", ".join(p["name"] for p in r["pesticides"]) or "_not detected: check the text_")
    L.append("\n### 1/ Our fruits")
    changed = [(p, fid, c) for p in r["pesticides"] for fid, c in p["fruits"].items() if c.get("changed", True)]
    same = [(p, fid) for p in r["pesticides"] for fid, c in p["fruits"].items() if not c.get("changed", True)]
    if changed:
        L.append("MRL in mg/kg, before → after (* = limit of quantification).\n")
        for p in r["pesticides"]:
            groups: dict[tuple, list[str]] = {}
            for fid, c in p["fruits"].items():
                if not c.get("changed", True):
                    continue
                b = c.get("before")
                bef = (fmt_v(b["value"]) if b else "") or "?"
                aft = fmt_v(c["new_value"]) or "?"
                excl = bool(t["has_transitional"] and not c["transition_ok"])
                groups.setdefault((bef, aft, evolution(c.get("change")), excl), []).append(labels[fid])
            if not groups:
                continue
            L.append(f"**{p['name']}**")
            for (bef, aft, ev, excl), fr in groups.items():
                L.append(f"- {', '.join(fr)}: `{bef} → {aft}` {ev}" + (" · ⚠️ **excluded from the transitional provision**" if excl else ""))
            L.append("")
    else:
        L.append("No MRL changes for our fruits.")
    if same:
        L.append(f"\n_{len(same)} MRLs re-published unchanged for our fruits (not listed)._")
    L.append("\n### 2/ Dates")
    L.append(f"- Published in the OJ: {_fr_date(d.get('publication'))}")
    L.append(f"- Entry into force: {_fr_date(d.get('entry_into_force'))}")
    if d.get("application"):
        for a in d["application"]:
            L.append(f"- Applicable from: **{_fr_date(a['date'])}**{_days_until(a['date'])}")
    else:
        L.append(f"- Applicable from entry into force{_days_until(d.get('entry_into_force'))}")
    L.append("\n### 3/ Products placed on the market before the application date")
    if t["has_transitional"]:
        L.append(f"> {t['text']}")
        if t.get("exceptions_text"):
            L.append(f"\n⚠️ **Exceptions**: {t['exceptions_text']}")
    else:
        L.append("**No transitional provision detected**: the new MRLs apply to all products from the application "
                 "date, including stocks already imported.")
    L.append("\n### 4/ EU approval status")
    for p in r["pesticides"]:
        s = p["eu_status"]
        lab = STATUS_EN.get(s.get("status"), "Not found in the EU database")
        extra = f" (expires {_fr_date(s.get('expiry_date'))})" if s.get("expiry_date") else ""
        L.append(f"- **{p['name']}**: {lab}{extra}")
    if r.get("parse_warnings"):
        L.append("\n### ⚠️ Please check manually")
        L += [f"- {w}" for w in r["parse_warnings"]]
    L.append("\n_Automatic analysis: confirm against the official text published in the OJ._")
    if cfg.get("github_mentions"):
        L.append("\ncc " + " ".join("@" + u for u in cfg["github_mentions"]))
    return "\n".join(L)


def _title(r: dict, cfg: dict) -> str:
    labels = {f["id"]: f.get("label_en") or f["label_fr"] for f in cfg["fruits"]}
    pests = ", ".join(p["name"] for p in r["pesticides"][:4]) + ("…" if len(r["pesticides"]) > 4 else "")
    ref = r["ref"].replace("(UE)", "(EU)")
    if r["impacted_fruits"]:
        fr = ", ".join(labels[f] for f in r["impacted_fruits"][:5]) + ("…" if len(r["impacted_fruits"]) > 5 else "")
        return f"⚠️ MRL {ref} – {pests} – affects: {fr}"
    return f"MRL {ref} – {pests} – no MRL changed on our fruits"


# --- canaux -----------------------------------------------------------------------------------

def github_issue(title: str, body: str, labels: list[str]) -> None:
    tok, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not (tok and repo):
        print(f"[issue not created – no GITHUB_TOKEN] {title}", file=sys.stderr)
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
    print("E-mail sent", file=sys.stderr)


def webhook(text: str) -> None:
    url = os.environ.get("WEBHOOK_URL")
    if url:
        requests.post(url, json={"text": text}, timeout=30)


def alert(r: dict, cfg: dict, test: bool = False) -> None:
    title, body = _title(r, cfg), summary_markdown(r, cfg)
    labels = ["new-amendment"] + (["fruits-impacted"] if r["impacted_fruits"] else [])
    if test:
        title = "🧪 TEST – " + title
        body = "**This is a TEST alert to check delivery. No new amendment has been published.**\n\n" + body
        labels = ["test-alert"]
    for fn in (lambda: github_issue(title, body, labels), lambda: email(title, body),
               lambda: webhook(f"{title}\n{r['links']['fr']}")):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            print(f"Alert failed: {e}", file=sys.stderr)


def first_run_summary(total: int, recent: list[dict], cfg: dict) -> None:
    body = (f"First run: {total} regulations amending Regulation (EC) No 396/2005 since "
            f"{cfg['start_date']} were analysed and are available on the dashboard"
            + (f" ({site_url()})" if site_url() else "") + f".\n\nOnly recently published acts ({len(recent)}) "
            "get an individual alert. Future publications will trigger an alert automatically.")
    try:
        github_issue("✅ MRL watch initialised", body, ["watch"])
    except Exception as e:  # noqa: BLE001
        print(e, file=sys.stderr)


def error_alert(errors: list[str], cfg: dict) -> None:
    body = "The MRL watch did not run correctly:\n\n" + "\n".join(f"- `{e}`" for e in errors[:20])
    body += "\n\nCheck the Actions tab. If the error persists for several days, the source (Cellar/EUR-Lex) may have changed."
    tok, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if tok and repo:  # pas de doublon : une seule issue d'erreur ouverte à la fois
        h = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"}
        r = requests.get(f"https://api.github.com/repos/{repo}/issues", headers=h,
                         params={"state": "open", "labels": "watch-error"}, timeout=30)
        if r.ok and r.json():
            requests.post(r.json()[0]["comments_url"], headers=h, json={"body": body}, timeout=30)
            return
    github_issue("❌ MRL watch: run error", body, ["watch-error"])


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
            "<title>MRL watch – Regulation (EC) 396/2005</title>"
            f"<link>{escape(base)}</link><description>Pesticide MRL amendments and impact on the tracked fruits"
            "</description>" + "".join(items) + "</channel></rss>")
