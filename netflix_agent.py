#!/usr/bin/env python3
"""
Netflix Belgium New Releases Agent
Scrape les nouvelles sorties Netflix BE, génère des résumés via Claude API,
et envoie un email HTML toutes les 48h.
Auteur : Jean-Marc Matline
Compatible Windows (PC) et Raspberry Pi
"""

import os
import sys
import json
import smtplib
import logging
import time
from datetime import datetime, date
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import requests
from bs4 import BeautifulSoup
import anthropic

# ─────────────────────────────────────────
# DÉTECTION PLATEFORME
# ─────────────────────────────────────────
IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    BASE_DIR = Path(r"C:\Users\jmmat\scripts\netflix_agent")
else:
    BASE_DIR = Path("/home/jean-marc/scripts/netflix_agent")

BASE_DIR.mkdir(parents=True, exist_ok=True)

# ─────────────────────────────────────────
# CONFIGURATION
# ─────────────────────────────────────────
CONFIG = {
    "ANTHROPIC_API_KEY":  os.getenv("ANTHROPIC_API_KEY", ""),
    "TMDB_API_KEY":       os.getenv("TMDB_API_KEY", ""),
    "TMDB_LANGUAGE":      "fr-BE",
    "EMAIL_FROM":         os.getenv("GMAIL_USER", ""),
    "EMAIL_TO":           os.getenv("GMAIL_TO",   ""),
    "GMAIL_APP_PASSWORD": os.getenv("GMAIL_APP_PASSWORD", ""),
    "STATE_FILE":         BASE_DIR / "seen_titles.json",
    "MAX_NEW_TITLES":     15,
    "WHATS_ON_NETFLIX_URL": "https://www.whats-on-netflix.com/new-on-netflix-this-week/",
}

# ─────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(str(BASE_DIR / "agent.log"), encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)


# ─────────────────────────────────────────
# 1. SCRAPING WHATS-ON-NETFLIX
# ─────────────────────────────────────────

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    )
}

def scrape_new_titles():
    log.info("Scraping whats-on-netflix.com ...")
    titles = []
    try:
        r = requests.get(CONFIG["WHATS_ON_NETFLIX_URL"], headers=HEADERS, timeout=20)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        for tag in soup.select("h2, h3, .title, li > strong, article h3"):
            text = tag.get_text(strip=True)
            if 3 < len(text) < 100:
                skip = ["new on netflix", "what's new", "movies", "series",
                        "documentaries", "this week", "this month", "coming soon",
                        "leaving netflix", "netflix original"]
                if not any(s in text.lower() for s in skip):
                    titles.append({"title": text, "type": "unknown"})

        seen = set()
        unique = []
        for t in titles:
            if t["title"] not in seen:
                seen.add(t["title"])
                unique.append(t)

        log.info(f"  -> {len(unique)} titres trouves sur whats-on-netflix")
        return unique[:CONFIG["MAX_NEW_TITLES"]]

    except Exception as e:
        log.error(f"Erreur scraping: {e}")
        return []


# ─────────────────────────────────────────
# 2. TMDB API
# ─────────────────────────────────────────

def fetch_tmdb_info(title):
    base = "https://api.themoviedb.org/3"
    params_base = {
        "api_key":  CONFIG["TMDB_API_KEY"],
        "query":    title,
        "language": CONFIG["TMDB_LANGUAGE"],
        "region":   "BE",
    }

    for media_type, endpoint in [("movie", "/search/movie"), ("tv", "/search/tv")]:
        try:
            r = requests.get(f"{base}{endpoint}", params=params_base, timeout=15)
            results = r.json().get("results", [])
            if not results:
                continue

            tmdb_id = results[0]["id"]
            det = requests.get(
                f"{base}/{media_type}/{tmdb_id}",
                params={"api_key": CONFIG["TMDB_API_KEY"], "language": CONFIG["TMDB_LANGUAGE"]},
                timeout=15,
            ).json()

            title_key = "title" if media_type == "movie" else "name"
            date_key  = "release_date" if media_type == "movie" else "first_air_date"
            genres    = [g["name"] for g in det.get("genres", [])]
            poster    = det.get("poster_path")

            return {
                "title":          det.get(title_key, title),
                "original_title": det.get("original_title") or det.get("original_name", ""),
                "type":           "film" if media_type == "movie" else "serie",
                "year":           (det.get(date_key) or "")[:4],
                "overview":       det.get("overview", ""),
                "vote_average":   round(det.get("vote_average", 0), 1),
                "vote_count":     det.get("vote_count", 0),
                "genres":         ", ".join(genres[:3]),
                "poster_url":     f"https://image.tmdb.org/t/p/w342{poster}" if poster else None,
                "tmdb_id":        tmdb_id,
                "media_type":     media_type,
            }
        except Exception as e:
            log.warning(f"TMDB {media_type} error pour '{title}': {e}")

    return None


# ─────────────────────────────────────────
# 3. CLAUDE API
# ─────────────────────────────────────────

def generate_claude_summary(tmdb_info):
    client = anthropic.Anthropic(api_key=CONFIG["ANTHROPIC_API_KEY"])

    prompt = f"""Tu es un critique cinema et series TV belge francophone. Voici les informations sur un titre Netflix :

Titre : {tmdb_info['title']} ({tmdb_info['original_title']})
Type : {tmdb_info['type']}
Annee : {tmdb_info['year']}
Genres : {tmdb_info['genres']}
Note TMDB : {tmdb_info['vote_average']}/10 ({tmdb_info['vote_count']} votes)
Resume TMDB : {tmdb_info['overview']}

Reponds UNIQUEMENT en JSON valide (sans markdown, sans backticks), avec exactement ces champs :
{{
  "resume": "Resume accrocheur en francais, 3-4 phrases, qui donne envie de regarder",
  "evaluation": "Evaluation critique courte en 2-3 phrases, points forts/faibles",
  "etoiles": 4,
  "a_voir": true,
  "ton": "dramatique / comique / thriller / documentaire / familial / etc."
}}

"etoiles" est un entier de 1 a 5 base sur la note TMDB.
"a_voir" est true si tu recommandes le visionnage, false sinon."""

    try:
        response = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=600,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = response.content[0].text.strip()
        raw = raw.replace("```json", "").replace("```", "").strip()
        return json.loads(raw)

    except json.JSONDecodeError as e:
        log.warning(f"JSON parse error Claude pour '{tmdb_info['title']}': {e}")
        return {
            "resume":     tmdb_info.get("overview", "Resume non disponible."),
            "evaluation": "Evaluation non disponible.",
            "etoiles":    max(1, round(tmdb_info["vote_average"] / 2)),
            "a_voir":     tmdb_info["vote_average"] >= 6.5,
            "ton":        "-",
        }
    except Exception as e:
        log.error(f"Erreur Claude API: {e}")
        return {"resume": "", "evaluation": "", "etoiles": 3, "a_voir": True, "ton": "-"}


# ─────────────────────────────────────────
# 4. ETAT PERSISTANT
# ─────────────────────────────────────────

def load_seen_titles():
    path = CONFIG["STATE_FILE"]
    if path.exists():
        try:
            return set(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            return set()
    return set()


def save_seen_titles(seen):
    CONFIG["STATE_FILE"].write_text(
        json.dumps(list(seen), ensure_ascii=False, indent=2),
        encoding="utf-8"
    )


# ─────────────────────────────────────────
# 5. EMAIL HTML
# ─────────────────────────────────────────

def stars_html(n):
    n = max(1, min(5, n))
    return f'<span style="color:#e50914;font-size:18px;">{"★"*n}{"☆"*(5-n)}</span>'

def badge_type(t):
    color = "#e50914" if t == "film" else "#1565c0"
    label = "FILM" if t == "film" else "SERIE"
    return f'<span style="background:{color};color:#fff;font-size:11px;padding:2px 7px;border-radius:4px;font-weight:bold;">{label}</span>'

def badge_recommande(a_voir):
    if a_voir:
        return '<span style="background:#2e7d32;color:#fff;font-size:11px;padding:2px 7px;border-radius:4px;">&#10003; A VOIR</span>'
    return '<span style="background:#757575;color:#fff;font-size:11px;padding:2px 7px;border-radius:4px;">~ MITIGE</span>'


def build_email_html(enriched_titles, run_date):
    cards = ""
    for item in enriched_titles:
        tmdb   = item["tmdb"]
        claude = item["claude"]

        poster_html = ""
        if tmdb.get("poster_url"):
            poster_html = f'<img src="{tmdb["poster_url"]}" alt="poster" style="width:90px;border-radius:6px;float:left;margin-right:14px;">'

        cards += f"""
        <div style="background:#1a1a1a;border-radius:10px;padding:18px;margin-bottom:22px;overflow:hidden;border-left:4px solid #e50914;">
          {poster_html}
          <div style="overflow:hidden;">
            <div style="margin-bottom:6px;">
              {badge_type(tmdb['type'])} &nbsp; {badge_recommande(claude.get('a_voir', True))}
              <span style="color:#888;font-size:12px;margin-left:8px;">{tmdb.get('year','')} &nbsp;&#183;&nbsp; {tmdb.get('genres','')}</span>
            </div>
            <h2 style="color:#fff;margin:6px 0 4px 0;font-size:18px;">{tmdb['title']}</h2>
            <div style="margin-bottom:8px;">
              {stars_html(claude.get('etoiles',3))}
              <span style="color:#aaa;font-size:13px;margin-left:6px;">TMDB {tmdb['vote_average']}/10 &nbsp;&#183;&nbsp; {claude.get('ton','-')}</span>
            </div>
            <p style="color:#ddd;font-size:14px;line-height:1.6;margin:0 0 8px 0;">{claude.get('resume','')}</p>
            <p style="color:#aaa;font-size:13px;font-style:italic;margin:0;border-top:1px solid #333;padding-top:8px;">&#127916; {claude.get('evaluation','')}</p>
          </div>
          <div style="clear:both;"></div>
        </div>"""

    nb = len(enriched_titles)
    return f"""<!DOCTYPE html>
<html lang="fr">
<head><meta charset="UTF-8"><title>Netflix Belgique</title></head>
<body style="background:#0f0f0f;font-family:'Helvetica Neue',Arial,sans-serif;color:#fff;margin:0;padding:20px;">
  <div style="max-width:640px;margin:0 auto;">
    <div style="text-align:center;margin-bottom:28px;">
      <div style="background:#e50914;display:inline-block;padding:10px 24px;border-radius:6px;">
        <span style="color:#fff;font-size:26px;font-weight:bold;letter-spacing:2px;">NETFLIX</span>
      </div>
      <h1 style="color:#fff;font-size:20px;margin:12px 0 4px 0;">Nouvelles sorties &mdash; Belgique</h1>
      <p style="color:#888;font-size:13px;margin:0;">{nb} nouveau{'x' if nb > 1 else ''} titre{'s' if nb > 1 else ''} &nbsp;&#183;&nbsp; {run_date}</p>
    </div>
    {cards if cards else '<p style="color:#888;text-align:center;">Aucun nouveau titre depuis le dernier envoi.</p>'}
    <div style="text-align:center;margin-top:28px;padding-top:14px;border-top:1px solid #333;color:#555;font-size:11px;">
      Agent Netflix &nbsp;&#183;&nbsp; Raspberry Pi &nbsp;&#183;&nbsp; Claude API<br>
      Resumés et évaluations générés par IA — à titre indicatif
    </div>
  </div>
</body>
</html>"""


# ─────────────────────────────────────────
# 6. ENVOI EMAIL
# ─────────────────────────────────────────

def send_email(html_body, nb_titles):
    pluriel = "s" if nb_titles > 1 else ""
    subject = f"Netflix Belgique - {nb_titles} nouvelle{pluriel} sortie{pluriel} ({date.today().strftime('%d/%m/%Y')})"

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = CONFIG["EMAIL_FROM"]
    msg["To"]      = CONFIG["EMAIL_TO"]
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    log.info(f"Envoi email vers {CONFIG['EMAIL_TO']} ...")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(CONFIG["EMAIL_FROM"], CONFIG["GMAIL_APP_PASSWORD"])
        server.sendmail(CONFIG["EMAIL_FROM"], CONFIG["EMAIL_TO"], msg.as_string())
    log.info("Email envoye avec succes.")


# ─────────────────────────────────────────
# 7. PIPELINE PRINCIPAL
# ─────────────────────────────────────────

def run():
    log.info("=" * 50)
    log.info(f"Netflix Agent demarre - {'Windows' if IS_WINDOWS else 'Raspberry Pi'}")
    log.info(f"Dossier : {BASE_DIR}")

    for key in ["ANTHROPIC_API_KEY", "TMDB_API_KEY", "EMAIL_FROM", "GMAIL_APP_PASSWORD"]:
        if not CONFIG[key]:
            log.error(f"Variable manquante : {key}")
            sys.exit(1)

    seen = load_seen_titles()
    log.info(f"Titres deja connus : {len(seen)}")

    scraped = scrape_new_titles()
    if not scraped:
        log.warning("Aucun titre recupere - arret.")
        return

    new_titles = [t for t in scraped if t["title"] not in seen]
    log.info(f"Nouveaux titres a traiter : {len(new_titles)}")

    if not new_titles:
        log.info("Aucun nouveau titre depuis le dernier run.")
        return

    enriched = []
    for item in new_titles[:CONFIG["MAX_NEW_TITLES"]]:
        title = item["title"]
        log.info(f"  -> {title}")

        tmdb = fetch_tmdb_info(title)
        if not tmdb:
            log.warning(f"     TMDB : rien trouve, on passe.")
            seen.add(title)
            continue

        log.info(f"     TMDB OK : {tmdb['title']} ({tmdb['type']}, {tmdb['year']}, {tmdb['vote_average']}/10)")
        time.sleep(0.5)

        claude_result = generate_claude_summary(tmdb)
        log.info(f"     Claude OK : {claude_result.get('etoiles',0)} etoiles, a_voir={claude_result.get('a_voir')}")
        time.sleep(1)

        enriched.append({"tmdb": tmdb, "claude": claude_result})
        seen.add(title)

    if not enriched:
        log.info("Aucun titre enrichi a envoyer.")
        save_seen_titles(seen)
        return

    run_date = datetime.now().strftime("%A %d %B %Y").capitalize()
    html = build_email_html(enriched, run_date)

    try:
        send_email(html, len(enriched))
    except Exception as e:
        log.error(f"Echec envoi email : {e}")

    save_seen_titles(seen)
    log.info(f"Agent termine - {len(enriched)} titres envoyes.")
    log.info("=" * 50)


if __name__ == "__main__":
    run()
