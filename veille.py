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
                nouvelles.append({"titre": titre, "lien": lien, "source": source,
                                  "score": score, "cat": cat, "date": date.isoformat() if date else None})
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
        if r.get("impact") in ajust:   # moyenne entre mots-clés et avis de Claude
            n["score"] = round((n["score"] + ajust[r["impact"]]) / 2)
    nouvelles[:] = sorted([n for n in nouvelles if n["score"] >= CFG["score_minimum"]], key=lambda n: -n["score"])


def format_news(n):
    heure = ""
    if n.get("date"):
        heure = datetime.fromisoformat(n["date"]).astimezone(TZ).strftime("%H:%M") + " · "
    titre = n.get("fr") or n["titre"]
    lien = f'<a href="{esc(n["lien"])}">{esc(titre)}</a>' if n.get("lien") else esc(titre)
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
    if autres:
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
def cotation(symbole):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbole)}?range=1d&interval=15m"
    meta = json.loads(get(url))["chart"]["result"][0]["meta"]
    prix = meta.get("regularMarketPrice")
    veille = meta.get("chartPreviousClose") or meta.get("previousClose")
    return prix, veille


def point_marches(titre):
    lignes = []
    for m in CFG["marches"]:
        try:
            prix, veille = cotation(m["symbole"])
            var = (prix / veille - 1) * 100 if veille else 0
            fleche = "🟢" if var > 0.05 else ("🔴" if var < -0.05 else "⚪")
            lignes.append(f"{fleche} {esc(m['nom'])} : <b>{prix:,.2f}</b> ({var:+.2f} %)")
        except Exception as e:
            print("Cotation indisponible", m["symbole"], e)
    if lignes:
        telegram(f"📊 <b>{titre}</b>\n\n" + "\n".join(lignes))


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
        etat.setdefault("attente_shabbat", []).extend(n for n in nouvelles if n["score"] >= CFG["seuil_moyen"])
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
            telegram(txt, son=True)

        alertes_calendrier(evts, etat, maintenant)

        # Points marchés à heures fixes, du lundi au vendredi (les futures ES rouvrent lundi 01:00 en Israël)
        if jour_ouvre:
            a_faire = [h for h in sorted(CFG["heures_point_marches"]) if passe(maintenant, h) and not faits.get("point" + h)]
            for h in a_faire:
                faits["point" + h] = 1
            if a_faire:   # si plusieurs heures sont passées (premier lancement), un seul point, le plus récent
                point_marches(f"Point marchés — {maintenant:%H:%M}")
            alertes_marches(etat, aujourdhui)

    with open(chemin, "w", encoding="utf-8") as f:
        json.dump(etat, f, ensure_ascii=False, indent=0)


if __name__ == "__main__":
    main()
