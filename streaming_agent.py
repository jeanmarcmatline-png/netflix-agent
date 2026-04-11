#!/usr/bin/env python3
"""
Streaming Belgium Agent — Netflix + Amazon Prime Video
Sources :
  - Netflix  : whats-on-netflix.com (scraping HTML, URLs dynamiques)
  - Prime    : JustWatch API non officielle (JSON) avec fallbacks
Auteur : Jean-Marc / Raspberry Pi + Windows
"""

import os
import sys
import json
import smtplib
import logging
import time
from datetime import datetime, date, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import requests
from bs4 import BeautifulSoup
import anthropic

IS_WINDOWS = sys.platform == "win32"
BASE_DIR = (
    Path(r"C:\Users\jmmat\scripts\netflix_agent") if IS_WINDOWS
    else Path("/home/jean-marc/scripts/netflix_agent")
)
BASE_DIR.mkdir(parents=True, exist_ok=True)

CONFIG = {
    "ANTHROPIC_API_KEY":  os.getenv("ANTHROPIC_API_KEY", ""),
    "TMDB_API_KEY":       os.getenv("TMDB_API_KEY", ""),
    "TMDB_LANGUAGE":      "fr-BE",
    "EMAIL_FROM":         os.getenv("GMAIL_USER", ""),
    "EMAIL_TO":           os.getenv("GMAIL_TO", ""),
    "GMAIL_APP_PASSWORD": os.getenv("GMAIL_APP_PASSWORD", ""),
    "STATE_FILE":         BASE_DIR / "seen_titles.json",
    "MAX_NEW_TITLES":     15,
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(str(BASE_DIR / "agent.log"), encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)

PLATFORMS = {
    "netflix": {"label": "NETFLIX",     "color": "#e50914", "icon": "🎬"},
    "prime":   {"label": "PRIME VIDEO", "color": "#00a8e0", "icon": "📺"},
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "fr-BE,fr;q=0.9,en;q=0.8",
}

SKIP_WORDS = [
    "new on netflix", "what's new", "whats on netflix", "movies", "series",
    "tv shows", "documentaries", "this week", "this month", "coming soon",
    "leaving", "netflix original", "top 10", "search", "home", "browse",
    "sign in", "sign up", "subscribe", "contact", "about", "privacy",
    "terms", "cookie", "advertisement", "read more", "see more", "load more",
    "amazon prime", "prime video", "justwatch",
]

def is_valid_title(text: str) -> bool:
    text = text.strip()
    if not (2 < len(text) < 80):
        return False
    tl = text.lower()
    if any(s in tl for s in SKIP_WORDS):
        return False
    if text.isdigit() or text.startswith("http"):
        return False
    if len(text.split()) > 10:
        return False
    return True

# ── NETFLIX SCRAPING ──────────────────────────────────────────────────────────

def get_netflix_sources() -> list:
    today = date.today()
    month_name = today.strftime("%B").lower()
    year = today.year
    sources = [
        f"https://www.whats-on-netflix.com/coming-soon/whats-coming-to-netflix-in-{month_name}-{year}/",
        f"https://www.whats-on-netflix.com/whats-new/new-on-netflix-{month_name}-{year}/",
    ]
    # URL semaine courante
    days_since_sunday = (today.weekday() + 1) % 7
    sunday = today - timedelta(days=days_since_sunday)
    end_day = sunday + timedelta(days=6)
    def ordinal(d):
        n = d.day
        suffix = "th" if 11<=n<=13 else {1:"st",2:"nd",3:"rd"}.get(n%10,"th")
        return f"{d.strftime('%B').lower()}-{n}{suffix}"
    slug = f"whats-coming-to-netflix-this-week-{ordinal(sunday)}-to-{end_day.day}th-{year}"
    sources.append(f"https://www.whats-on-netflix.com/coming-soon/{slug}/")
    return sources

def scrape_netflix_titles() -> list:
    log.info("[NETFLIX] Scraping ...")
    all_titles = []
    seen_local = set()

    for url in get_netflix_sources():
        log.info(f"  {url}")
        try:
            r = requests.get(url, headers=HEADERS, timeout=20)
            if r.status_code != 200:
                log.warning(f"  HTTP {r.status_code}")
                time.sleep(1)
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            found = 0
            for tag in soup.select(".entry-content li, .post-content li, article li"):
                text = tag.get_text(strip=True)
                text = text.split("(")[0].split("—")[0].split("–")[0].split(" Netflix")[0].strip()
                if is_valid_title(text) and text.lower() not in seen_local:
                    seen_local.add(text.lower())
                    all_titles.append(text)
                    found += 1
            for tag in soup.select(".entry-content strong, .post-content strong"):
                text = tag.get_text(strip=True).split("(")[0].strip()
                if is_valid_title(text) and text.lower() not in seen_local:
                    seen_local.add(text.lower())
                    all_titles.append(text)
                    found += 1
            log.info(f"  → +{found} titres (total {len(all_titles)})")
            time.sleep(1.5)
        except Exception as e:
            log.warning(f"  Erreur : {e}")

    log.info(f"[NETFLIX] {len(all_titles)} titres uniques")
    return [{"title": t, "platform": "netflix"} for t in all_titles]

# ── PRIME VIDEO VIA JUSTWATCH ─────────────────────────────────────────────────

def fetch_prime_justwatch() -> list:
    log.info("[PRIME] Scraping FlixPatrol Top 10 Belgique ...")
    titles = []

    today = date.today().strftime("%Y-%m-%d")
    url = f"https://flixpatrol.com/top10/amazon-prime/belgium/{today}/"

    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            # Essayer sans date (page courante)
            url = "https://flixpatrol.com/top10/amazon-prime/belgium/"
            r = requests.get(url, headers=HEADERS, timeout=20)

        soup = BeautifulSoup(r.text, "html.parser")

        # FlixPatrol liste les titres dans des liens avec classe spécifique
        for tag in soup.select("a.hover\\:underline, .title, h2 a, h3 a, td a"):
            text = tag.get_text(strip=True)
            if is_valid_title(text):
                titles.append(text)

        # Fallback : tous les liens internes vers des titres
        if not titles:
            for tag in soup.select("a[href*='/title/']"):
                text = tag.get_text(strip=True)
                if is_valid_title(text):
                    titles.append(text)

        log.info(f"  FlixPatrol : {len(titles)} titres")

    except Exception as e:
        log.warning(f"  FlixPatrol erreur : {e}")

    # Dédupliquer
    seen = set()
    unique = []
    for t in titles:
        tl = t.lower()
        if tl not in seen:
            seen.add(tl)
            unique.append(t)

    log.info(f"[PRIME] {len(unique)} titres uniques")
    return [{"title": t, "platform": "prime"} for t in unique]

# ── TMDB ──────────────────────────────────────────────────────────────────────

def fetch_tmdb_info(title: str) -> dict | None:
    base = "https://api.themoviedb.org/3"
    params = {"api_key": CONFIG["TMDB_API_KEY"], "query": title,
              "language": CONFIG["TMDB_LANGUAGE"], "region": "BE"}
    for media_type, endpoint in [("movie", "/search/movie"), ("tv", "/search/tv")]:
        try:
            r = requests.get(f"{base}{endpoint}", params=params, timeout=15)
            results = r.json().get("results", [])
            if not results:
                continue
            tmdb_id = results[0]["id"]
            det = requests.get(
                f"{base}/{media_type}/{tmdb_id}",
                params={"api_key": CONFIG["TMDB_API_KEY"], "language": CONFIG["TMDB_LANGUAGE"]},
                timeout=15,
            ).json()
            tk = "title" if media_type == "movie" else "name"
            dk = "release_date" if media_type == "movie" else "first_air_date"
            genres = [g["name"] for g in det.get("genres", [])]
            poster = det.get("poster_path")
            return {
                "title":          det.get(tk, title),
                "original_title": det.get("original_title") or det.get("original_name", ""),
                "type":           "film" if media_type == "movie" else "série",
                "year":           (det.get(dk) or "")[:4],
                "overview":       det.get("overview", ""),
                "vote_average":   round(det.get("vote_average", 0), 1),
                "vote_count":     det.get("vote_count", 0),
                "genres":         ", ".join(genres[:3]),
                "poster_url":     f"https://image.tmdb.org/t/p/w342{poster}" if poster else None,
            }
        except Exception as e:
            log.warning(f"TMDB {media_type} erreur '{title}': {e}")
    return None

# ── CLAUDE ────────────────────────────────────────────────────────────────────

def generate_claude_summary(tmdb: dict, platform: str) -> dict:
    client = anthropic.Anthropic(api_key=CONFIG["ANTHROPIC_API_KEY"])
    pl = "Netflix" if platform == "netflix" else "Amazon Prime Video"
    prompt = f"""Tu es un critique cinéma belge. Titre sur {pl} :
Titre : {tmdb['title']} ({tmdb['original_title']})
Type : {tmdb['type']} | Année : {tmdb['year']} | Genres : {tmdb['genres']}
Note TMDB : {tmdb['vote_average']}/10 ({tmdb['vote_count']} votes)
Résumé TMDB : {tmdb['overview']}

JSON uniquement (sans markdown) :
{{"resume":"3-4 phrases en français","evaluation":"2-3 phrases critique","etoiles":4,"a_voir":true,"ton":"genre de ton"}}"""
    try:
        resp = anthropic.Anthropic(api_key=CONFIG["ANTHROPIC_API_KEY"]).messages.create(
            model="claude-sonnet-4-20250514", max_tokens=500,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = resp.content[0].text.strip().replace("```json","").replace("```","").strip()
        return json.loads(raw)
    except Exception as e:
        log.warning(f"Claude erreur '{tmdb['title']}': {e}")
        return {
            "resume": tmdb.get("overview",""), "evaluation": "",
            "etoiles": max(1, round(tmdb["vote_average"]/2)),
            "a_voir": tmdb["vote_average"] >= 6.5, "ton": "—",
        }

# ── ÉTAT ──────────────────────────────────────────────────────────────────────

def load_seen_titles() -> set:
    p = CONFIG["STATE_FILE"]
    if p.exists():
        try: return set(json.loads(p.read_text(encoding="utf-8")))
        except: return set()
    return set()

def save_seen_titles(seen: set):
    CONFIG["STATE_FILE"].write_text(
        json.dumps(sorted(seen), ensure_ascii=False, indent=2), encoding="utf-8")

# ── EMAIL ─────────────────────────────────────────────────────────────────────

def stars_html(n, color):
    n = max(1, min(5, n))
    return f'<span style="color:{color};">{"★"*n}{"☆"*(5-n)}</span>'

def bdg(label, bg):
    return (f'<span style="background:{bg};color:#fff;font-size:10px;'
            f'padding:2px 5px;border-radius:3px;">{label}</span>')

def render_section(enriched, platform):
    if not enriched: return ""
    p = PLATFORMS[platform]
    color = p["color"]
    films  = [i for i in enriched if i["tmdb"]["type"] == "film"]
    series = [i for i in enriched if i["tmdb"]["type"] == "série"]

    def cards(items, label):
        if not items: return ""
        html = f'<h3 style="color:#aaa;font-size:12px;margin:12px 0 8px 0;text-transform:uppercase;">{label}</h3>'
        for item in items:
            t = item["tmdb"]; c = item["claude"]
            poster = (f'<img src="{t["poster_url"]}" style="width:70px;border-radius:4px;float:left;margin-right:10px;">'
                      if t.get("poster_url") else "")
            avb = bdg("✓ À VOIR","#2e7d32") if c.get("a_voir",True) else bdg("~ MITIGÉ","#616161")
            html += f"""<div style="background:#1e1e1e;border-radius:7px;padding:12px;margin-bottom:10px;overflow:hidden;border-left:3px solid {color};">
{poster}<div style="overflow:hidden;">
<div style="margin-bottom:3px;">{bdg(t['type'].upper(),color)} &nbsp; {avb} <span style="color:#555;font-size:11px;margin-left:5px;">{t.get('year','')} · {t.get('genres','')}</span></div>
<h4 style="color:#fff;margin:3px 0;font-size:14px;">{t['title']}</h4>
<div style="margin-bottom:4px;">{stars_html(c.get('etoiles',3),color)} <span style="color:#666;font-size:11px;margin-left:4px;">TMDB {t['vote_average']}/10 · {c.get('ton','—')}</span></div>
<p style="color:#ddd;font-size:13px;line-height:1.5;margin:0 0 4px 0;">{c.get('resume','')}</p>
<p style="color:#777;font-size:12px;font-style:italic;margin:0;border-top:1px solid #252525;padding-top:4px;">{c.get('evaluation','')}</p>
</div><div style="clear:both;"></div></div>"""
        return html

    nb = len(enriched)
    return f"""<div style="margin-bottom:26px;">
<div style="background:{color};border-radius:7px;padding:10px 15px;margin-bottom:12px;">
<span style="color:#fff;font-size:17px;font-weight:bold;letter-spacing:2px;">{p['icon']} {p['label']}</span>
<span style="color:rgba(255,255,255,0.7);font-size:12px;margin-left:8px;">{nb} titre{'s' if nb!=1 else ''} · {len(films)} film{'s' if len(films)!=1 else ''} · {len(series)} série{'s' if len(series)!=1 else ''}</span>
</div>
{cards(films,'🎬 Films')}{cards(series,'📺 Séries')}
</div>"""

def build_email(n_data, p_data, run_date):
    total = len(n_data)+len(p_data)
    return f"""<!DOCTYPE html><html lang="fr"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="background:#0f0f0f;font-family:Arial,sans-serif;color:#fff;margin:0;padding:14px;">
<div style="max-width:620px;margin:0 auto;">
<div style="text-align:center;margin-bottom:20px;">
<h1 style="color:#fff;font-size:18px;margin:0 0 4px 0;">🍿 Streaming Belgique — Nouvelles sorties</h1>
<p style="color:#444;font-size:12px;margin:0;">{total} titre{'s' if total!=1 else ''} · {run_date}</p>
</div>
{render_section(n_data,'netflix') or '<p style="color:#333;font-size:12px;text-align:center;">Netflix : aucun nouveau titre.</p>'}
{render_section(p_data,'prime') or '<p style="color:#333;font-size:12px;text-align:center;">Prime Video : aucun nouveau titre.</p>'}
<div style="text-align:center;margin-top:20px;color:#222;font-size:10px;">Streaming Agent · Raspberry Pi · Claude API · TMDB</div>
</div></body></html>"""

def send_email(html, nb_n, nb_p):
    total = nb_n+nb_p
    subject = f"🍿 Streaming BE — {total} sortie{'s' if total!=1 else ''} (N:{nb_n}/P:{nb_p}) · {date.today().strftime('%d/%m/%Y')}"
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = CONFIG["EMAIL_FROM"]
    msg["To"]      = CONFIG["EMAIL_TO"]
    msg.attach(MIMEText(html, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(CONFIG["EMAIL_FROM"], CONFIG["GMAIL_APP_PASSWORD"])
        s.sendmail(CONFIG["EMAIL_FROM"], CONFIG["EMAIL_TO"], msg.as_string())
    log.info("Email envoyé.")

# ── PIPELINE ──────────────────────────────────────────────────────────────────

def process_titles(titles, seen):
    new = [t for t in titles if t["title"] not in seen]
    log.info(f"  {len(new)} nouveaux à traiter")
    enriched = []
    for i, item in enumerate(new[:CONFIG["MAX_NEW_TITLES"]], 1):
        title = item["title"]
        log.info(f"  [{i}] {title}")
        tmdb = fetch_tmdb_info(title)
        if not tmdb:
            seen.add(title); continue
        log.info(f"     {tmdb['title']} ({tmdb['type']}, {tmdb['year']}, {tmdb['vote_average']}/10)")
        time.sleep(0.4)
        c = generate_claude_summary(tmdb, item["platform"])
        log.info(f"     Claude : {c.get('etoiles',0)}★")
        time.sleep(0.7)
        enriched.append({"tmdb": tmdb, "claude": c, "platform": item["platform"]})
        seen.add(title)
    return enriched

def run():
    log.info("="*60)
    log.info(f"Streaming Agent — {'Windows' if IS_WINDOWS else 'Raspberry Pi'}")
    for key in ["ANTHROPIC_API_KEY","TMDB_API_KEY","EMAIL_FROM","GMAIL_APP_PASSWORD"]:
        if not CONFIG[key]:
            log.error(f"Variable manquante : {key}"); sys.exit(1)

    seen = load_seen_titles()
    log.info(f"Titres connus : {len(seen)}")

    log.info("--- Scraping Netflix ---")
    n_scraped = scrape_netflix_titles()
    log.info("--- Scraping Prime ---")
    p_scraped = fetch_prime_justwatch()

    log.info("--- Enrichissement Netflix ---")
    n_enriched = process_titles(n_scraped, seen)
    log.info("--- Enrichissement Prime ---")
    p_enriched = process_titles(p_scraped, seen)

    total = len(n_enriched)+len(p_enriched)
    if total == 0:
        log.info("Aucun nouveau titre."); save_seen_titles(seen); return

    log.info(f"Bilan : {total} (Netflix:{len(n_enriched)}, Prime:{len(p_enriched)})")
    run_date = datetime.now().strftime("%A %d %B %Y").capitalize()
    html = build_email(n_enriched, p_enriched, run_date)
    try:
        send_email(html, len(n_enriched), len(p_enriched))
    except Exception as e:
        log.error(f"Échec email : {e}")
    save_seen_titles(seen)
    log.info(f"Terminé — {total} titres envoyés.")

if __name__ == "__main__":
    run()
