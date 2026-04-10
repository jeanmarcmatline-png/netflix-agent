#!/usr/bin/env python3
"""
Netflix Belgium New Releases Agent
Scrape les nouvelles sorties Netflix BE, génère des résumés via Claude API,
et envoie un email HTML toutes les 48h.
Auteur : Jean-Marc / Raspberry Pi
"""

import os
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
# CONFIGURATION — à adapter
# ─────────────────────────────────────────
CONFIG = {
    # Anthropic
    "ANTHROPIC_API_KEY": os.getenv("ANTHROPIC_API_KEY", "sk-ant-XXXX"),

    # TMDB (gratuit sur https://www.themoviedb.org/settings/api)
    "TMDB_API_KEY": os.getenv("TMDB_API_KEY", "XXXX"),
    "TMDB_LANGUAGE": "fr-BE",

    # Email (Gmail avec mot de passe applicatif)
    "EMAIL_FROM": os.getenv("GMAIL_USER", "ton.adresse@gmail.com"),
    "EMAIL_TO":   os.getenv("GMAIL_TO",   "ton.adresse@gmail.com"),
    "GMAIL_APP_PASSWORD": os.getenv("GMAIL_APP_PASSWORD", "xxxx xxxx xxxx xxxx"),

    # Fichier d'état (titres déjà envoyés)
    "STATE_FILE": Path("/home/pi/netflix_agent/seen_titles.json"),

    # Nombre max de titres à traiter par run (pour limiter les appels API)
    "MAX_NEW_TITLES": 15,

    # Source de scraping
    "WHATS_ON_NETFLIX_URL": "https://www.whats-on-netflix.com/new-on-netflix-this-week/",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler("/home/pi/netflix_agent/agent.log"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)


# ─────────────────────────────────────────
# 1. SCRAPING WHATS-ON-NETFLIX
# ─────────────────────────────────────────

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux armv7l) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    )
}

def scrape_new_titles() -> list[dict]:
    """
    Scrape whats-on-netflix.com pour récupérer les nouvelles sorties.
    Retourne une liste de dict { title, year, type }
    """
    log.info("Scraping whats-on-netflix.com ...")
    titles = []
    try:
        r = requests.get(CONFIG["WHATS_ON_NETFLIX_URL"], headers=HEADERS, timeout=20)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        # Les titres sont listés dans des <h3> ou <li> selon la mise en page
        # Stratégie: chercher toutes les balises titre dans les sections de contenu
        for tag in soup.select("h2, h3, .title, li > strong, article h3"):
            text = tag.get_text(strip=True)
            if len(text) > 3 and len(text) < 100:
                # Éviter les titres de section génériques
                skip = ["new on netflix", "what's new", "movies", "series",
                        "documentaries", "this week", "this month"]
                if not any(s in text.lower() for s in skip):
                    titles.append({"title": text, "type": "unknown"})

        # Dédupliquer
        seen = set()
        unique = []
        for t in titles:
            if t["title"] not in seen:
                seen.add(t["title"])
                unique.append(t)

        log.info(f"  → {len(unique)} titres trouvés sur whats-on-netflix")
        return unique[:CONFIG["MAX_NEW_TITLES"]]

    except Exception as e:
        log.error(f"Erreur scraping whats-on-netflix: {e}")
        return []


def fetch_tmdb_info(title: str) -> dict | None:
    """
    Cherche un titre sur TMDB et retourne ses métadonnées.
    """
    base = "https://api.themoviedb.org/3"
    params = {
        "api_key": CONFIG["TMDB_API_KEY"],
        "query": title,
        "language": CONFIG["TMDB_LANGUAGE"],
        "region": "BE",
    }

    # Cherche d'abord comme film, puis comme série
    for media_type, endpoint in [("movie", "/search/movie"), ("tv", "/search/tv")]:
        try:
            r = requests.get(f"{base}{endpoint}", params=params, timeout=15)
            data = r.json()
            results = data.get("results", [])
            if results:
                item = results[0]
                tmdb_id = item["id"]

                # Détails complets
                detail_url = f"{base}/{media_type}/{tmdb_id}"
                det = requests.get(detail_url, params={
                    "api_key": CONFIG["TMDB_API_KEY"],
                    "language": CONFIG["TMDB_LANGUAGE"],
                    "append_to_response": "credits",
                }, timeout=15).json()

                title_key = "title" if media_type == "movie" else "name"
                date_key = "release_date" if media_type == "movie" else "first_air_date"

                genres = [g["name"] for g in det.get("genres", [])]
                poster = det.get("poster_path")
                poster_url = f"https://image.tmdb.org/t/p/w342{poster}" if poster else None

                return {
                    "title": det.get(title_key, title),
                    "original_title": det.get("original_title") or det.get("original_name", ""),
                    "type": "film" if media_type == "movie" else "série",
                    "year": (det.get(date_key) or "")[:4],
                    "overview": det.get("overview", ""),
                    "vote_average": round(det.get("vote_average", 0), 1),
                    "vote_count": det.get("vote_count", 0),
                    "genres": ", ".join(genres[:3]),
                    "poster_url": poster_url,
                    "tmdb_id": tmdb_id,
                    "media_type": media_type,
                }
        except Exception as e:
            log.warning(f"TMDB {media_type} search error for '{title}': {e}")

    return None


# ─────────────────────────────────────────
# 2. GÉNÉRATION VIA CLAUDE API
# ─────────────────────────────────────────

def generate_claude_summary(tmdb_info: dict) -> dict:
    """
    Demande à Claude de produire un résumé éditorial et une évaluation.
    Retourne { summary_fr, stars, recommendation }
    """
    client = anthropic.Anthropic(api_key=CONFIG["ANTHROPIC_API_KEY"])

    prompt = f"""Tu es un critique cinéma et séries TV belge. Voici les informations sur un titre Netflix :

Titre : {tmdb_info['title']} ({tmdb_info['original_title']})
Type : {tmdb_info['type']}
Année : {tmdb_info['year']}
Genres : {tmdb_info['genres']}
Note TMDB : {tmdb_info['vote_average']}/10 ({tmdb_info['vote_count']} votes)
Résumé TMDB : {tmdb_info['overview']}

Réponds UNIQUEMENT en JSON valide (sans markdown), avec exactement ces champs :
{{
  "resume": "Résumé accrocheur en français, 3-4 phrases, qui donne envie de regarder",
  "evaluation": "Évaluation critique courte en 2-3 phrases, mentionnant les points forts/faibles",
  "etoiles": 4,
  "a_voir": true,
  "ton": "Indiquer le ton : dramatique / comique / thriller / documentaire / familial / etc."
}}

Le champ "etoiles" est un entier de 1 à 5 basé sur la note TMDB et le contexte.
"a_voir" est true si tu recommandes le visionnage, false sinon."""

    try:
        response = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=600,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = response.content[0].text.strip()
        # Nettoyer d'éventuels backticks
        raw = raw.replace("```json", "").replace("```", "").strip()
        return json.loads(raw)
    except json.JSONDecodeError as e:
        log.warning(f"JSON parse error Claude pour '{tmdb_info['title']}': {e}")
        return {
            "resume": tmdb_info.get("overview", "Résumé non disponible."),
            "evaluation": "Évaluation non disponible.",
            "etoiles": round(tmdb_info["vote_average"] / 2),
            "a_voir": tmdb_info["vote_average"] >= 6.5,
            "ton": "—",
        }
    except Exception as e:
        log.error(f"Erreur Claude API: {e}")
        return {
            "resume": tmdb_info.get("overview", ""),
            "evaluation": "",
            "etoiles": 3,
            "a_voir": True,
            "ton": "—",
        }


# ─────────────────────────────────────────
# 3. GESTION DE L'ÉTAT (titres déjà vus)
# ─────────────────────────────────────────

def load_seen_titles() -> set:
    path = CONFIG["STATE_FILE"]
    if path.exists():
        try:
            return set(json.loads(path.read_text()))
        except Exception:
            return set()
    return set()


def save_seen_titles(seen: set):
    CONFIG["STATE_FILE"].parent.mkdir(parents=True, exist_ok=True)
    CONFIG["STATE_FILE"].write_text(json.dumps(list(seen), ensure_ascii=False, indent=2))


# ─────────────────────────────────────────
# 4. GÉNÉRATION DE L'EMAIL HTML
# ─────────────────────────────────────────

STAR_FULL  = "★"
STAR_EMPTY = "☆"

def stars_html(n: int) -> str:
    n = max(1, min(5, n))
    return f'<span style="color:#e50914;font-size:18px;">{STAR_FULL*n}{STAR_EMPTY*(5-n)}</span>'

def badge(media_type: str) -> str:
    color = "#e50914" if media_type == "film" else "#1565c0"
    label = "FILM" if media_type == "film" else "SÉRIE"
    return (f'<span style="background:{color};color:#fff;font-size:11px;'
            f'padding:2px 7px;border-radius:4px;font-weight:bold;">{label}</span>')

def recommande_badge(a_voir: bool) -> str:
    if a_voir:
        return '<span style="background:#2e7d32;color:#fff;font-size:11px;padding:2px 7px;border-radius:4px;">✓ À VOIR</span>'
    return '<span style="background:#757575;color:#fff;font-size:11px;padding:2px 7px;border-radius:4px;">~ MITIGÉ</span>'


def build_email_html(enriched_titles: list[dict], run_date: str) -> str:
    cards = ""
    for item in enriched_titles:
        tmdb = item["tmdb"]
        claude = item["claude"]

        poster_html = ""
        if tmdb.get("poster_url"):
            poster_html = (
                f'<img src="{tmdb["poster_url"]}" alt="poster" '
                f'style="width:90px;border-radius:6px;float:left;margin-right:14px;">'
            )

        cards += f"""
        <div style="background:#1a1a1a;border-radius:10px;padding:18px;margin-bottom:22px;
                    overflow:hidden;border-left:4px solid #e50914;">
          {poster_html}
          <div style="overflow:hidden;">
            <div style="margin-bottom:6px;">
              {badge(tmdb['type'])}
              {recommande_badge(claude.get('a_voir', True))}
              <span style="color:#888;font-size:12px;margin-left:8px;">{tmdb.get('year','')} · {tmdb.get('genres','')}</span>
            </div>
            <h2 style="color:#fff;margin:6px 0 4px 0;font-size:18px;">{tmdb['title']}</h2>
            <div style="margin-bottom:8px;">
              {stars_html(claude.get('etoiles',3))}
              <span style="color:#aaa;font-size:13px;margin-left:6px;">
                TMDB {tmdb['vote_average']}/10 · Ton : {claude.get('ton','—')}
              </span>
            </div>
            <p style="color:#ddd;font-size:14px;line-height:1.6;margin:0 0 8px 0;">
              {claude.get('resume','')}
            </p>
            <p style="color:#aaa;font-size:13px;font-style:italic;margin:0;border-top:1px solid #333;padding-top:8px;">
              🎬 {claude.get('evaluation','')}
            </p>
          </div>
          <div style="clear:both;"></div>
        </div>
        """

    nb = len(enriched_titles)
    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Nouvelles sorties Netflix Belgique</title>
</head>
<body style="background:#0f0f0f;font-family:'Helvetica Neue',Arial,sans-serif;
             color:#fff;margin:0;padding:20px;">
  <div style="max-width:640px;margin:0 auto;">

    <!-- Header -->
    <div style="text-align:center;margin-bottom:28px;">
      <div style="background:#e50914;display:inline-block;padding:10px 24px;border-radius:6px;">
        <span style="color:#fff;font-size:26px;font-weight:bold;letter-spacing:2px;">NETFLIX</span>
      </div>
      <h1 style="color:#fff;font-size:20px;margin:12px 0 4px 0;">
        Nouvelles sorties — Belgique
      </h1>
      <p style="color:#888;font-size:13px;margin:0;">
        {nb} nouveau{'x' if nb > 1 else ''} titre{'s' if nb > 1 else ''} · {run_date}
      </p>
    </div>

    <!-- Cards -->
    {cards if cards else '<p style="color:#888;text-align:center;">Aucun nouveau titre détecté depuis le dernier envoi.</p>'}

    <!-- Footer -->
    <div style="text-align:center;margin-top:28px;padding-top:14px;
                border-top:1px solid #333;color:#555;font-size:11px;">
      Agent Netflix · Raspberry Pi · Généré par Claude API<br>
      Résumés et évaluations générés par IA — à titre indicatif
    </div>
  </div>
</body>
</html>"""


# ─────────────────────────────────────────
# 5. ENVOI EMAIL
# ─────────────────────────────────────────

def send_email(html_body: str, nb_titles: int):
    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"🎬 Netflix Belgique — {nb_titles} nouvelle{'s' if nb_titles > 1 else ''} sortie{'s' if nb_titles > 1 else ''} ({date.today().strftime('%d/%m/%Y')})"
    msg["From"]    = CONFIG["EMAIL_FROM"]
    msg["To"]      = CONFIG["EMAIL_TO"]

    msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(CONFIG["EMAIL_FROM"], CONFIG["GMAIL_APP_PASSWORD"])
            server.sendmail(CONFIG["EMAIL_FROM"], CONFIG["EMAIL_TO"], msg.as_string())
        log.info(f"Email envoyé à {CONFIG['EMAIL_TO']}")
    except Exception as e:
        log.error(f"Erreur envoi email: {e}")
        raise


# ─────────────────────────────────────────
# 6. PIPELINE PRINCIPAL
# ─────────────────────────────────────────

def run():
    log.info("=== Netflix Agent démarré ===")

    # Charger les titres déjà envoyés
    seen = load_seen_titles()
    log.info(f"Titres déjà connus : {len(seen)}")

    # Scraper les nouveaux titres
    scraped = scrape_new_titles()
    if not scraped:
        log.warning("Aucun titre récupéré, arrêt.")
        return

    # Filtrer les titres non encore vus
    new_titles = [t for t in scraped if t["title"] not in seen]
    log.info(f"Nouveaux titres à traiter : {len(new_titles)}")

    if not new_titles:
        log.info("Aucun nouveau titre depuis le dernier run.")
        return

    # Pour chaque nouveau titre : TMDB + Claude
    enriched = []
    for item in new_titles[:CONFIG["MAX_NEW_TITLES"]]:
        title = item["title"]
        log.info(f"  Traitement : {title}")

        tmdb = fetch_tmdb_info(title)
        if not tmdb:
            log.warning(f"  TMDB : rien trouvé pour '{title}', on passe.")
            seen.add(title)
            continue

        log.info(f"  TMDB OK : {tmdb['title']} ({tmdb['type']}, {tmdb['year']})")
        time.sleep(0.5)  # poli avec TMDB

        claude_result = generate_claude_summary(tmdb)
        log.info(f"  Claude OK : {claude_result.get('etoiles',0)}★ a_voir={claude_result.get('a_voir')}")
        time.sleep(1)  # poli avec Claude

        enriched.append({"tmdb": tmdb, "claude": claude_result})
        seen.add(title)

    if not enriched:
        log.info("Aucun titre enrichi à envoyer.")
        save_seen_titles(seen)
        return

    # Construire et envoyer l'email
    run_date = datetime.now().strftime("%A %d %B %Y").capitalize()
    html = build_email_html(enriched, run_date)
    send_email(html, len(enriched))

    # Sauvegarder l'état
    save_seen_titles(seen)
    log.info(f"=== Agent terminé — {len(enriched)} titres envoyés ===")


if __name__ == "__main__":
    run()
