"""
Feed SPX — veille des infos qui peuvent faire bouger le S&P 500, en séance et hors séance.

Tourne sur GitHub Actions toutes les 10 minutes et envoie sur Telegram :
  - le fil d'actualités (Fed, macro, géopolitique, résultats des géantes tech), classé par impact ;
  - le brief du matin : calendrier macro US du jour + résultats des géantes tech ;
  - une alerte avant chaque annonce macro à fort impact (CPI, NFP, FOMC...) ;
  - des points marchés à heures fixes (futures ES/NQ, VIX, taux, dollar, pétrole, Asie, Europe) ;
  - des alertes quand les futures ES ou le VIX bougent fort.
Seules les alertes 🔴 font sonner le téléphone ; le reste arrive en silencieux.
"""
import hashlib
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

ICI = os.path.dirname(os.path.abspath(__file__))
TZ = ZoneInfo("Asia/Jerusalem")
TZ_NY = ZoneInfo("America/New_York")
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
CLE_CLAUDE = os.environ.get("ANTHROPIC_API_KEY", "")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]

with open(os.path.join(ICI, "config.json"), encoding="utf-8") as f:
    CFG = json.load(f)

# ---------------------------------------------------------------- mots-clés
# (catégorie, poids, expression). Le score d'une news = somme des poids trouvés dans le titre + résumé.
MOTS = [
    ("Fed", 4, r"\bfomc\b|rate (cut|hike)s?|(cuts|raises|holds|hikes) (interest )?rates|dot plot|fed minutes"),
    ("Fed", 3, r"\bwarsh\b|\bpowell\b|fed chair"),
    ("Fed", 2, r"federal reserve|\bthe fed\b|\bfed'?s?\b|waller|jefferson|bowman|\bbarr\b|goolsbee|logan|hammack|kashkari|musalem|schmid|\bdaly\b|bostic|\bmiran\b|paulson|barkin|williams"),
    ("Macro", 4, r"\bcpi\b|consumer price|\bpce\b|nonfarm|payrolls|jobs report"),
    ("Macro", 3, r"\bppi\b|producer price|unemployment rate|\bgdp\b|retail sales|\bism\b|core inflation"),
    ("Macro", 2, r"inflation|jobless claims|\bjolts\b|\bpmi\b|recession|stagflation|consumer (sentiment|confidence)"),
    ("Taux", 3, r"debt ceiling|government shutdown|downgrade|credit rating"),
    ("Taux", 2, r"treasury yields?|10-year|bond (market|selloff|sell-off|rout)|treasur(y|ies) auction|bank of japan|\bboj\b|\becb\b|yen carry"),
    ("Géopolitique", 4, r"strait of hormuz|nuclear (strike|test|weapon)|invasion|declares? war"),
    ("Géopolitique", 3, r"tariffs?|trade war|trade deal|export controls?|missiles?|airstrikes?|\bstrikes? on\b|attack|taiwan|\bopec\b"),
    ("Géopolitique", 2, r"sanctions?|ceasefire|\bwar\b|\biran\b|russia|ukraine|china|beijing|xi jinping|north korea|oil prices?|\bcrude\b|white house|executive order"),
    ("Géopolitique", 1, r"\btrump\b|supreme court|israel|gaza|hezbollah|houthis?"),
    ("Marché", 4, r"circuit breaker|trading halt|flash crash"),
    ("Marché", 3, r"sell-?off|plunges?|tumbles?|\bcrash|\brout\b|biggest (drop|fall|gain)"),
    ("Marché", 2, r"s&p ?500|\bspx\b|stock futures|dow futures|nasdaq|wall street|\bvix\b|volatility|record high|rall(y|ies)|surges?|soars?"),
    ("Crédit", 3, r"bank (failure|run|collapse)|\bdefault\b|bankruptcy|credit (event|crunch)|contagion"),
    ("Tech", 2, r"nvidia|\bapple\b|microsoft|amazon|alphabet|google|\bmeta\b|tesla|broadcom|openai|\bai bubble|\bchips?\b|semiconductor"),
]
MOTS = [(c, p, re.compile(e, re.I)) for c, p, e in MOTS]
RESULTATS = re.compile(r"earnings|results|guidance|revenue|outlook|forecast|quarter", re.I)

# Sens probable d'une news (utilisé pour le biais quand Claude n'est pas activé)
HAUSSE = re.compile(r"rall(y|ies)|surges?|soars?|jumps?|gains?|climbs?|record high|beats?|tops estimates|cool(s|ing|er)|eases|slows|rate cuts?|cuts rates|ceasefire|trade deal|stimulus|upgrade|rebound", re.I)
BAISSE = re.compile(r"tumbles?|plunges?|slides?|\bfalls?\b|drops?|sinks?|sell-?off|\brout\b|miss(es)?\b|hotter|accelerat|rate hikes?|raises rates|tariffs?|sanctions?|missiles?|attack|strikes? on|\bwar\b|invasion|recession|downgrade|\bdefault\b|layoffs|shutdown|warns?|fears?", re.I)


def sens_mots(texte):
    d = len(HAUSSE.findall(texte)) - len(BAISSE.findall(texte))
    return (d > 0) - (d < 0)


def score_news(texte, bonus=0):
    total, cats = bonus, {}
    for cat, poids, rx in MOTS:
        if rx.search(texte):
            total += poids
            cats[cat] = cats.get(cat, 0) + poids
    if cats.get("Tech") and RESULTATS.search(texte):
        total += 2
        cats["Résultats"] = cats.pop("Tech") + 2
    cat = max(cats, key=cats.get) if cats else "Divers"
    return total, cat


def niveau(score):
    if score >= CFG["seuil_fort"]:
        return "🔴"
    if score >= CFG["seuil_moyen"]:
        return "🟠"
    return "🟡"


# ---------------------------------------------------------------- outils
def get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def telegram(msg, son=False):
    print(("TELEGRAM 🔔 > " if son else "TELEGRAM 🔕 > ") + msg.replace("\n", " | ")[:300])
    if not TOKEN or not CHAT_ID:
        return
    # Telegram limite un message à 4096 caractères : on découpe aux sauts de ligne
    morceaux, cur = [], ""
    for ligne in msg.split("\n"):
        if len(cur) + len(ligne) + 1 > 3900:
            morceaux.append(cur)
            cur = ""
        cur += ligne + "\n"
    morceaux.append(cur)
    for m in morceaux:
        data = urllib.parse.urlencode({
            "chat_id": CHAT_ID, "text": m, "parse_mode": "HTML",
            "disable_web_page_preview": "true", "disable_notification": "false" if son else "true",
        }).encode()
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data, timeout=20)
        except Exception as e:
            print("Erreur Telegram :", e)


def esc(t):
    return html.escape(t or "", quote=False)


def hm(s):
    h, m = s.split(":")
    return int(h), int(m)


def passe(maintenant, heure):
    """Vrai si l'heure 'HH:MM' (Israël) est passée aujourd'hui."""
    h, m = hm(heure)
    return (maintenant.hour, maintenant.minute) >= (h, m)


def passe_ny(maintenant, heure):
    """Vrai si l'heure 'HH:MM' de New York est passée (suit tout seul les changements d'heure)."""
    ny = maintenant.astimezone(TZ_NY)
    return (ny.hour, ny.minute) >= hm(heure)


def en_shabbat(maintenant):
    if not CFG.get("pause_shabbat"):
        return False
    jd, hd = CFG["shabbat_debut"].split()
    jf, hf = CFG["shabbat_fin"].split()
    debut = JOURS.index(jd) * 1440 + hm(hd)[0] * 60 + hm(hd)[1]
    fin = JOURS.index(jf) * 1440 + hm(hf)[0] * 60 + hm(hf)[1]
    t = maintenant.weekday() * 1440 + maintenant.hour * 60 + maintenant.minute
    return debut <= t < fin


# ---------------------------------------------------------------- 1. actualités
def url_source(s):
    if "recherche" in s:
        q = urllib.parse.quote(s["recherche"])
        return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
    return s["url"]


def lire_flux(contenu):
    """Renvoie [(titre, lien, résumé, date)] pour un flux RSS ou Atom."""
    racine = ET.fromstring(contenu)
    out = []
    for it in racine.iter():
        tag = it.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        champs = {}
        for c in it:
            nom = c.tag.split("}")[-1]
            if nom == "link" and c.get("href"):
                champs.setdefault("link", c.get("href"))
            elif c.text:
                champs.setdefault(nom, c.text.strip())
        titre = champs.get("title", "")
        lien = champs.get("link", champs.get("guid", ""))
        resume = re.sub(r"<[^>]+>", " ", champs.get("description", champs.get("summary", "")))[:400]
        brut = champs.get("pubDate") or champs.get("published") or champs.get("updated") or champs.get("date")
        date = None
        if brut:
            try:
                date = parsedate_to_datetime(brut)
            except Exception:
                try:
                    date = datetime.fromisoformat(brut.replace("Z", "+00:00"))
                except Exception:
                    date = None
            if date and date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
        if titre:
            out.append((titre, lien, resume, date))
    return out


def cle_titre(titre):
    t = re.sub(r"\s+-\s+[^-]{2,40}$", "", titre)          # « ... - Reuters » (Google News)
    t = re.sub(r"[^a-z0-9 ]", "", t.lower())
    return hashlib.sha1(" ".join(t.split()[:12]).encode()).hexdigest()[:16]


def collecter_news(etat, maintenant):
    vus = set(etat.get("vus", []))
    premier_passage = not vus
    limite = maintenant - timedelta(hours=CFG["age_max_heures"])
    pannes = etat.setdefault("pannes", {})
    nouvelles = []
    for s in CFG["sources"]:
        nom = s["nom"] + (" · " + s["recherche"][:25] if "recherche" in s else "")
        try:
            items = lire_flux(get(url_source(s)))
            pannes[nom] = 0
        except Exception as e:
            pannes[nom] = pannes.get(nom, 0) + 1
            print(f"Source en panne : {nom} ({e})")
            if pannes[nom] == 6:   # ~1 heure de panne
                telegram(f"⚠️ La source « {esc(nom)} » ne répond plus depuis 1 heure.")
            continue
        for titre, lien, resume, date in items:
            cle = cle_titre(titre)
            if cle in vus:
                continue
            vus.add(cle)
            if date and date < limite:
                continue
            source = s["nom"]
            m = re.search(r"\s+-\s+([^-]{2,40})$", titre)
            if "recherche" in s and m:
                source, titre = m.group(1), titre[: m.start()]
            score, cat = score_news(titre + " " + resume, s.get("bonus", 0))
            if score >= CFG["score_minimum"]:
                nouvelles.append({"titre": titre, "lien": lien, "source": source, "score": score, "cat": cat,
                                  "s": sens_mots(titre), "date": date.isoformat() if date else None})
    etat["vus"] = (etat.get("vus", []) + [v for v in vus if v not in set(etat.get("vus", []))])[-3000:]
    if premier_passage:
        print(f"Premier passage : {len(nouvelles)} news mémorisées sans envoi.")
        return []
    return sorted(nouvelles, key=lambda n: -n["score"])


def traduire(nouvelles):
    """Optionnel : traduit les titres en français et ajuste l'impact avec Claude (si ANTHROPIC_API_KEY est défini)."""
    if not (CLE_CLAUDE and CFG.get("traduction_claude") and nouvelles):
        return
    liste = "\n".join(f"{i}. {n['titre']}" for i, n in enumerate(nouvelles[:40]))
    consigne = (
        "Tu aides un trader d'options sur le SPX. Pour chaque titre de news ci-dessous, donne : "
        "une traduction française courte et claire (max 20 mots), l'impact probable sur le S&P 500 "
        "(fort, moyen, faible, nul) et le sens probable (hausse, baisse, incertain). "
        "Réponds uniquement par un tableau JSON : "
        '[{"i":0,"fr":"...","impact":"fort","sens":"baisse"}]\n\n' + liste
    )
    corps = json.dumps({"model": CFG["modele_claude"], "max_tokens": 4000,
                        "messages": [{"role": "user", "content": consigne}]}).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", corps, headers={
        "x-api-key": CLE_CLAUDE, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            texte = json.load(r)["content"][0]["text"]
        reponses = json.loads(texte[texte.index("["): texte.rindex("]") + 1])
    except Exception as e:
        print("Traduction Claude impossible :", e)
        return
    ajust = {"fort": CFG["seuil_fort"], "moyen": CFG["seuil_moyen"], "faible": CFG["score_minimum"], "nul": 0}
    for r in reponses:
        try:
            n = nouvelles[int(r["i"])]
        except (KeyError, ValueError, IndexError):
            continue
        n["fr"] = r.get("fr")
        n["sens"] = {"hausse": "📈", "baisse": "📉"}.get(r.get("sens"), "")
        n["s"] = {"hausse": 1, "baisse": -1}.get(r.get("sens"), 0)
        if r.get("impact") in ajust:   # moyenne entre mots-clés et avis de Claude
            n["score"] = round((n["score"] + ajust[r["impact"]]) / 2)
    nouvelles[:] = sorted([n for n in nouvelles if n["score"] >= CFG["score_minimum"]], key=lambda n: -n["score"])


def traduction_google(texte):
    """Traduction gratuite en français (service public de Google Traduction, sans clé). Renvoie None si échec."""
    try:
        q = urllib.parse.urlencode({"client": "gtx", "sl": "auto", "tl": "fr", "dt": "t", "q": texte})
        rep = json.loads(get("https://translate.googleapis.com/translate_a/single?" + q, timeout=10))
        return "".join(m[0] for m in rep[0] if m and m[0]).strip() or None
    except Exception as e:
        print("Traduction Google impossible :", e)
        return None


def lien_francais(url):
    """Ouvre l'article traduit en français par Google Traduction."""
    return "https://translate.google.com/translate?" + urllib.parse.urlencode({"sl": "auto", "tl": "fr", "u": url})


def format_news(n):
    heure = ""
    if n.get("date"):
        heure = datetime.fromisoformat(n["date"]).astimezone(TZ).strftime("%H:%M") + " · "
    if not n.get("fr") and CFG.get("traduction_francais", True):
        n["fr"] = traduction_google(n["titre"])
    titre = n.get("fr") or n["titre"]
    if n.get("lien"):
        if CFG.get("traduction_francais", True):
            lien = (f'<a href="{esc(lien_francais(n["lien"]))}">{esc(titre)}</a>'
                    f' <a href="{esc(n["lien"])}">(original)</a>')
        else:
            lien = f'<a href="{esc(n["lien"])}">{esc(titre)}</a>'
    else:
        lien = esc(titre)
    if n["score"] >= CFG["seuil_fort"]:
        lien = f"<b>{lien}</b>"
    return f'{niveau(n["score"])}{n.get("sens", "")} <i>{esc(n["cat"])}</i> — {lien}\n     <code>{heure}{esc(n["source"])}</code>'


def envoyer_news(nouvelles):
    if not nouvelles:
        return
    fortes = [n for n in nouvelles if n["score"] >= CFG["seuil_fort"]]
    autres = [n for n in nouvelles if n["score"] < CFG["seuil_fort"]]
    if fortes:
        telegram("🔴🔴 <b>IMPACT FORT POSSIBLE SUR LE SPX</b> 🔴🔴\n\n" + "\n\n".join(map(format_news, fortes)), son=True)
    if autres and CFG.get("fil_secondaire"):   # 🟠/🟡 désactivés par défaut
        telegram("📰 <b>Fil SPX</b>\n\n" + "\n\n".join(map(format_news, autres)))


# ---------------------------------------------------------------- 2. calendrier macro
def calendrier(etat, maintenant):
    cal = etat.get("calendrier", {})
    age = maintenant - datetime.fromisoformat(cal["maj"]) if cal.get("maj") else timedelta(days=9)
    if age > timedelta(hours=4):   # le site limite les appels : 1 lecture toutes les 4 h suffit
        try:
            brut = json.loads(get("https://nfs.faireconomy.media/ff_calendar_thisweek.json"))
            evts = [e for e in brut if e.get("country") == "USD" and e.get("impact") in ("High", "Medium")]
            cal = {"maj": maintenant.isoformat(), "evts": evts}
            etat["calendrier"] = cal
        except Exception as e:
            print("Calendrier indisponible :", e)
    return cal.get("evts", [])


def format_evt(e):
    h = datetime.fromisoformat(e["date"]).astimezone(TZ).strftime("%H:%M")
    icone = "🔴" if e["impact"] == "High" else "🟠"
    prev = []
    if e.get("forecast"):
        prev.append(f"prévu {e['forecast']}")
    if e.get("previous"):
        prev.append(f"préc. {e['previous']}")
    return f"{icone} <b>{h}</b> {esc(e['title'])}" + (f" <i>({esc(', '.join(prev))})</i>" if prev else "")


def alertes_calendrier(evts, etat, maintenant):
    faits = etat.setdefault("annonces_alertees", [])
    avance = timedelta(minutes=CFG["minutes_avant_annonce"])
    bientot = []
    for e in evts:
        d = datetime.fromisoformat(e["date"])
        cle = e["title"] + e["date"]
        if e["impact"] == "High" and timedelta(0) <= d - maintenant <= avance and cle not in faits:
            bientot.append(e)
            faits.append(cle)
    etat["annonces_alertees"] = faits[-100:]
    if bientot:
        telegram("⏰ <b>ANNONCE MACRO DANS QUELQUES MINUTES</b>\n\n" + "\n".join(map(format_evt, bientot)), son=True)


# ---------------------------------------------------------------- 3. résultats des géantes tech
def resultats_du_jour(jour):
    try:
        url = f"https://api.nasdaq.com/api/calendar/earnings?date={jour.isoformat()}"
        rows = (json.loads(get(url)).get("data") or {}).get("rows") or []
    except Exception as e:
        print("Calendrier des résultats indisponible :", e)
        return None
    moment = {"time-pre-market": "avant l'ouverture", "time-after-hours": "après la clôture"}
    return [f"{r['symbol']} ({moment.get(r.get('time'), 'heure non précisée')})"
            for r in rows if r.get("symbol") in CFG["megacaps"]]


# ---------------------------------------------------------------- 4. marchés
def meta_yahoo(symbole):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbole)}?range=1d&interval=15m"
    return json.loads(get(url))["chart"]["result"][0]["meta"]


def cotation(symbole):
    meta = meta_yahoo(symbole)
    prix = meta.get("regularMarketPrice")
    veille = meta.get("chartPreviousClose") or meta.get("previousClose")
    return prix, veille


# ---------------------------------------------------------------- 5. prévisions : ampleur, biais, fiabilité
def seances_restantes(maintenant):
    """Séances US restantes cette semaine, aujourd'hui compris (vendredi = 1)."""
    return max(1, 5 - maintenant.weekday()) if maintenant.weekday() < 5 else 5


def mouvement_attendu(maintenant):
    """Mouvement attendu du SPX à ~68 % (1 écart-type), tiré du VIX1D (jour) et du VIX (reste de la semaine)."""
    spx, _ = cotation("^GSPC")
    vix, _ = cotation("^VIX")
    try:
        vix1d, _ = cotation("^VIX1D")
    except Exception:
        vix1d = vix
    n = seances_restantes(maintenant)
    jour = spx * vix1d / 100 / 252 ** 0.5
    semaine = spx * vix / 100 * (n / 252) ** 0.5
    return {"spx": spx, "vix": vix, "vix1d": vix1d, "jour": jour, "semaine": semaine, "n": n}


def memoriser_sentiment(etat, nouvelles, maintenant):
    rec = etat.setdefault("recentes", [])
    rec += [{"t": maintenant.isoformat(), "s": n.get("s", 0), "w": n["score"]} for n in nouvelles if n.get("s")]
    limite = maintenant - timedelta(hours=CFG["heures_sentiment"])
    etat["recentes"] = [r for r in rec if datetime.fromisoformat(r["t"]) >= limite][-400:]


def biais(etat):
    """Combine le mouvement des futures ES, le ton des news récentes et le VIX. Renvoie (sens, confiance, score, raisons)."""
    raisons, total, poids = [], 0.0, 0.0
    try:
        es, es_veille = cotation("ES=F")
        v = (es / es_veille - 1) * 100
        total += 0.55 * max(-1, min(1, v / 1.0))
        poids += 0.55
        raisons.append(f"futures ES {v:+.2f} %")
    except Exception as e:
        print("Biais : ES indisponible", e)
    rec = etat.get("recentes", [])
    if rec:
        hausse = sum(r["w"] for r in rec if r["s"] > 0)
        baisse = sum(r["w"] for r in rec if r["s"] < 0)
        if hausse + baisse:
            total += 0.30 * (hausse - baisse) / (hausse + baisse)
            poids += 0.30
            raisons.append(f"news {sum(r['s'] > 0 for r in rec)}↑ / {sum(r['s'] < 0 for r in rec)}↓")
    try:
        vix, vix_veille = cotation("^VIX")
        v = (vix / vix_veille - 1) * 100
        total += 0.15 * max(-1, min(1, -v / 8))
        poids += 0.15
        raisons.append(f"VIX {v:+.1f} %")
    except Exception as e:
        print("Biais : VIX indisponible", e)
    if not poids:
        return None
    score = total / poids
    sens = "hausse" if score > 0.2 else ("baisse" if score < -0.2 else "neutre")
    confiance = "forte" if abs(score) > 0.8 else ("modérée" if abs(score) > 0.5 else "faible")
    return sens, confiance, round(score, 2), ", ".join(raisons)


def texte_prevision(etat, maintenant):
    lignes = []
    try:
        em = mouvement_attendu(maintenant)
        s = em["spx"]
        lignes.append(f"📏 <b>Mouvement attendu aujourd'hui</b> : ±{em['jour']:.0f} pts (±{em['jour'] / s * 100:.2f} %)"
                      f"\n     fourchette {s - em['jour']:,.0f} – {s + em['jour']:,.0f}  <i>(VIX1D {em['vix1d']:.1f})</i>")
        lignes.append(f"📏 <b>Reste de la semaine</b> ({em['n']} séance{'s' if em['n'] > 1 else ''}) : "
                      f"±{em['semaine']:.0f} pts (±{em['semaine'] / s * 100:.2f} %)"
                      f"\n     fourchette {s - em['semaine']:,.0f} – {s + em['semaine']:,.0f}  <i>(VIX {em['vix']:.1f})</i>")
        sem_pct = em["semaine"] / s * 100
        put, call = CFG["strikes_2dacs_pct"]["put"], CFG["strikes_2dacs_pct"]["call"]
        lignes.append(f"🎯 <b>Tes strikes 2DACS</b> : put −{put} % = {put / sem_pct:.1f} σ, call +{call} % = {call / sem_pct:.1f} σ"
                      + ("  ⚠️ <b>dans le mouvement attendu</b>" if min(put, call) < sem_pct else ""))
        etat["_em"] = em
    except Exception as e:
        print("Mouvement attendu indisponible :", e)
    b = biais(etat)
    if b:
        sens, conf, score, raisons = b
        icone = {"hausse": "📈", "baisse": "📉", "neutre": "➖"}[sens]
        lignes.append(f"{icone} <b>Biais indicatif : {sens}</b> (confiance {conf}, score {score:+.2f})\n     <i>{esc(raisons)}</i>")
        etat["_biais"] = {"sens": sens, "score": score}
    if not lignes:
        return ""
    return "\n".join(lignes) + "\n<i>Le biais est une estimation, pas une prévision fiable : vérifie son bilan avant de t'en servir.</i>"


def enregistrer_prevision(etat, maintenant):
    """La prévision « officielle » est celle d'avant l'ouverture ; elle est notée le soir."""
    if etat.get("_biais") and etat.get("_em"):
        etat.setdefault("previsions", {})[maintenant.astimezone(TZ_NY).date().isoformat()] = {
            "sens": etat["_biais"]["sens"], "score": etat["_biais"]["score"],
            "ref": etat["_em"]["spx"], "em": round(etat["_em"]["jour"], 1)}


def clotures_spx():
    """Clôtures du SPX des derniers jours : {date New York: clôture}."""
    url = "https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?range=1mo&interval=1d"
    r = json.loads(get(url))["chart"]["result"][0]
    out = {}
    for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]):
        if c is not None:
            out[datetime.fromtimestamp(t, TZ_NY).date().isoformat()] = c
    return out


def evaluer_previsions(etat, maintenant):
    """Note les prévisions dont la séance est terminée (y compris celle du vendredi, notée après Shabbat)."""
    ny = maintenant.astimezone(TZ_NY)
    a_noter = [j for j, p in etat.get("previsions", {}).items() if "reel" not in p
               and (j < ny.date().isoformat() or (j == ny.date().isoformat() and passe_ny(maintenant, CFG["heure_bilan_ny"])))]
    textes = []
    if not a_noter:
        return textes
    try:
        clotures = clotures_spx()
    except Exception as e:
        print("Évaluation impossible :", e)
        return textes
    jours = sorted(clotures)
    for j in sorted(a_noter):
        p = etat["previsions"][j]
        if j not in clotures or jours.index(j) == 0:
            if j < ny.date().isoformat():
                p["reel"] = None   # marché fermé ce jour-là
            continue
        cloture, veille = clotures[j], clotures[jours[jours.index(j) - 1]]
        pts = cloture - veille
        p["reel"] = round(pts, 1)
        juste = None if p["sens"] == "neutre" else ((pts > 0) == (p["sens"] == "hausse"))
        dans_em = abs(pts) <= p["em"]
        p["juste"], p["dans_em"] = juste, dans_em
        verdict = "➖ biais neutre, pas noté" if juste is None else ("✅ biais juste" if juste else "❌ biais faux")
        d = datetime.fromisoformat(j)
        textes.append(f"🧾 <b>Bilan du {JOURS[d.weekday()]} {d:%d/%m}</b>\n"
                      f"SPX clôture {cloture:,.2f} ({pts:+.1f} pts, {pts / veille * 100:+.2f} %)\n"
                      f"Biais annoncé : {p['sens']} → {verdict}\n"
                      f"Mouvement attendu ±{p['em']:.0f} pts → {'✅ resté dedans' if dans_em else '⚠️ dépassé'}")
    return textes


def statistiques(etat):
    notes = [p for p in etat.get("previsions", {}).values() if p.get("reel") is not None]
    if not notes:
        return ""
    avec_sens = [p for p in notes if p.get("juste") is not None]
    justes = sum(p["juste"] for p in avec_sens)
    dedans = sum(p["dans_em"] for p in notes)
    txt = f"📊 <b>Fiabilité depuis le début</b> ({len(notes)} séances)\n"
    if avec_sens:
        txt += f"Biais juste : <b>{justes}/{len(avec_sens)}</b> ({justes / len(avec_sens) * 100:.0f} %) — le hasard ferait ~50 %\n"
    txt += f"SPX resté dans le mouvement attendu : <b>{dedans}/{len(notes)}</b> ({dedans / len(notes) * 100:.0f} %) — théorie ~68 %"
    if len(notes) < 20:
        txt += "\n<i>Encore trop peu de séances pour conclure (il en faut au moins 20–30).</i>"
    return txt


def texte_marches():
    lignes = []
    for m in CFG["marches"]:
        try:
            prix, veille = cotation(m["symbole"])
            var = (prix / veille - 1) * 100 if veille else 0
            fleche = "🟢" if var > 0.05 else ("🔴" if var < -0.05 else "⚪")
            lignes.append(f"{fleche} {esc(m['nom'])} : <b>{prix:,.2f}</b> ({var:+.2f} %)")
        except Exception as e:
            print("Cotation indisponible", m["symbole"], e)
    return "\n".join(lignes)


def point_marches(titre):
    txt = texte_marches()
    if txt:
        telegram(f"📊 <b>{titre}</b>\n\n" + txt)


def alertes_marches(etat, aujourdhui):
    faits = etat.setdefault("alertes_marche", {})
    if faits.get("jour") != aujourdhui:
        faits.clear()
        faits["jour"] = aujourdhui
    messages = []
    try:
        prix, veille = cotation("ES=F")
        var = (prix / veille - 1) * 100
        for seuil in CFG["alertes_es_pct"]:
            cle = f"es{'+' if var > 0 else '-'}{seuil}"
            if abs(var) >= seuil and cle not in faits:
                faits[cle] = 1
                if seuil == max(s for s in CFG["alertes_es_pct"] if abs(var) >= s):
                    sens = "monte" if var > 0 else "baisse"
                    messages.append(f"Futures S&P 500 (ES) : {sens} de <b>{var:+.2f} %</b> ({prix:,.2f})")
    except Exception as e:
        print("ES indisponible :", e)
    try:
        vix, vix_veille = cotation("^VIX")
        var = (vix / vix_veille - 1) * 100
        if var >= CFG["alerte_vix_hausse_pct"] and "vix_hausse" not in faits:
            faits["vix_hausse"] = 1
            messages.append(f"VIX en hausse de <b>{var:+.1f} %</b> ({vix:.2f})")
        for n in CFG["alertes_vix_niveaux"]:
            if vix >= n and f"vix{n}" not in faits:
                faits[f"vix{n}"] = 1
                messages.append(f"VIX au-dessus de <b>{n}</b> ({vix:.2f})")
    except Exception as e:
        print("VIX indisponible :", e)
    if messages:
        telegram("🔴🔴 <b>MOUVEMENT DE MARCHÉ</b> 🔴🔴\n\n" + "\n".join(messages), son=True)


# ---------------------------------------------------------------- programme principal
def main():
    maintenant = datetime.now(TZ)
    if len(sys.argv) > 1 and sys.argv[1] == "--test":
        telegram("✅ Feed SPX connecté. Tu recevras ici le fil d'actus, le brief du matin et les alertes.", son=True)
        return
    chemin = os.path.join(ICI, "etat.json")
    try:
        with open(chemin, encoding="utf-8") as f:
            etat = json.load(f)
    except Exception:
        etat = {}
    aujourdhui = maintenant.date().isoformat()
    faits = etat.setdefault("faits_du_jour", {})
    if faits.get("jour") != aujourdhui:
        etat["faits_du_jour"] = faits = {"jour": aujourdhui}

    # Pendant Shabbat : rien n'est envoyé ; les news fortes sont mises de côté pour un résumé à la sortie
    shabbat = en_shabbat(maintenant)
    nouvelles = collecter_news(etat, maintenant)
    if shabbat:
        etat.setdefault("attente_shabbat", []).extend(n for n in nouvelles if n["score"] >= CFG["seuil_fort"])
        etat["attente_shabbat"] = etat["attente_shabbat"][-60:]
        print(f"Shabbat : {len(nouvelles)} news, envoi suspendu.")
    else:
        if etat.get("attente_shabbat"):
            attente = sorted(etat.pop("attente_shabbat"), key=lambda n: -n["score"])
            traduire(attente)
            telegram("🕯️ <b>Ce qui s'est passé pendant Shabbat</b>\n<i>(les futures ES rouvrent dimanche à 01:00)</i>\n\n"
                     + "\n\n".join(map(format_news, attente[:25])), son=True)
        traduire(nouvelles)
        envoyer_news(nouvelles)
    memoriser_sentiment(etat, nouvelles, maintenant)

    evts = calendrier(etat, maintenant)
    jour_ouvre = maintenant.weekday() < 5

    if not shabbat:
        # Brief du matin
        if jour_ouvre and passe(maintenant, CFG["heure_brief_matin"]) and not faits.get("brief") \
                and not passe(maintenant, "16:30"):   # inutile après l'ouverture de Wall Street
            faits["brief"] = 1
            jour_ny = maintenant.astimezone(TZ_NY).date()
            du_jour = [e for e in evts if datetime.fromisoformat(e["date"]).astimezone(TZ).date() == maintenant.date()]
            txt = f"☀️ <b>Brief SPX — {JOURS[maintenant.weekday()]} {maintenant:%d/%m}</b>\n\n<b>Calendrier macro US (heure d'Israël)</b>\n"
            txt += "\n".join(map(format_evt, du_jour)) if du_jour else "Aucune annonce importante aujourd'hui."
            res = resultats_du_jour(jour_ny)
            if res is not None:
                txt += "\n\n<b>Résultats des géantes tech aujourd'hui</b>\n" + (", ".join(res) if res else "Aucun.")
            a_venir = [e for e in evts if e["impact"] == "High"
                       and datetime.fromisoformat(e["date"]).astimezone(TZ).date() > maintenant.date()]
            if a_venir:
                txt += "\n\n<b>Plus tard cette semaine</b>\n" + "\n".join(
                    f"🔴 {JOURS[datetime.fromisoformat(e['date']).astimezone(TZ).weekday()]} "
                    f"{datetime.fromisoformat(e['date']).astimezone(TZ):%H:%M} {esc(e['title'])}" for e in a_venir)
            marches = texte_marches()
            if marches:
                txt += "\n\n<b>Marchés</b>\n" + marches
            prev = texte_prevision(etat, maintenant)
            if prev:
                txt += "\n\n<b>Prévision (provisoire)</b>\n" + prev
            telegram(txt, son=True)

        alertes_calendrier(evts, etat, maintenant)

        # Points marchés supplémentaires (facultatifs, "heures_point_marches" dans config.json) (les futures ES rouvrent lundi 01:00 en Israël)
        if jour_ouvre:
            a_faire = [h for h in sorted(CFG["heures_point_marches"]) if passe(maintenant, h) and not faits.get("point" + h)]
            for h in a_faire:
                faits["point" + h] = 1
            if a_faire:   # si plusieurs heures sont passées (premier lancement), un seul point, le plus récent
                point_marches(f"Point marchés — {maintenant:%H:%M}")
            alertes_marches(etat, aujourdhui)

        # Prévision officielle juste avant l'ouverture (09:05 à New York), notée le soir après la clôture
        jour_ny_ouvre = maintenant.astimezone(TZ_NY).weekday() < 5
        if jour_ny_ouvre and passe_ny(maintenant, CFG["heure_prevision_ny"]) and not passe_ny(maintenant, "09:30") \
                and not faits.get("prevision"):
            faits["prevision"] = 1
            prev = texte_prevision(etat, maintenant)
            if prev:
                enregistrer_prevision(etat, maintenant)
            marches = texte_marches()
            txt = "🎯 <b>Avant l'ouverture de Wall Street</b>\n\n" + (marches + "\n\n" if marches else "") + prev
            if marches or prev:
                telegram(txt)
        # Message de clôture (16:20 à New York) : marchés + bilan de la prévision du jour
        bilans = evaluer_previsions(etat, maintenant)
        if jour_ny_ouvre and passe_ny(maintenant, CFG["heure_bilan_ny"]) and not faits.get("cloture"):
            faits["cloture"] = 1
            marches = texte_marches()
            txt = f"🔔 <b>Clôture de Wall Street — {maintenant:%d/%m}</b>\n\n" + (marches + "\n\n" if marches else "")
            txt += "\n\n".join(bilans + ([statistiques(etat)] if bilans else []))
            telegram(txt.strip())
        elif bilans:   # ex. bilan du vendredi, envoyé à la sortie de Shabbat
            telegram("\n\n".join(bilans + [statistiques(etat)]))
        prev = etat.get("previsions", {})
        etat["previsions"] = dict(sorted(prev.items())[-400:])

    etat.pop("_em", None)
    etat.pop("_biais", None)
    with open(chemin, "w", encoding="utf-8") as f:
        json.dump(etat, f, ensure_ascii=False, indent=0)


if __name__ == "__main__":
    # « --boucle 340 » : refait un passage toutes les 10 minutes pendant 340 minutes, sans dépendre d'un déclencheur externe
    if len(sys.argv) > 2 and sys.argv[1] == "--boucle":
        import time
        fin = time.time() + float(sys.argv[2]) * 60
        while True:
            try:
                main()
            except Exception as e:
                print("Erreur pendant le passage :", e)
            if time.time() + 600 > fin:
                break
            time.sleep(600 - time.time() % 600)
    else:
        main()
