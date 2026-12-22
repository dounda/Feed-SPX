"""
Alerte « mouvement rapide » du SPX : un message Telegram (avec son) dès que le SPX
bouge d'au moins 20 points en quelques minutes, à la hausse comme à la baisse.

- Pendant la séance US (09:30–16:00 à New York) : indice SPX (^GSPC).
- Hors séance : futures ES (attention, Yahoo les donne avec ~10 min de retard).
Le script surveille en continu pendant ~55 minutes ; le workflow le relance aussitôt.
Réglages : section "mouvement_rapide" de config.json.
"""
import time
from collections import deque
from datetime import datetime

import veille as V

C = V.CFG["mouvement_rapide"]


def source(maintenant):
    ny = maintenant.astimezone(V.TZ_NY)
    minutes = ny.hour * 60 + ny.minute
    if ny.weekday() < 5 and 9 * 60 + 30 <= minutes < 16 * 60:
        return "^GSPC", "SPX"
    return "ES=F", "Futures ES"


def marche_ouvert(maintenant):
    """Futures ES : du dimanche 18:00 au vendredi 17:00 (New York), pause chaque jour de 17:00 à 18:00."""
    ny = maintenant.astimezone(V.TZ_NY)
    j, t = ny.weekday(), ny.hour * 60 + ny.minute
    if j == 5 or (j == 6 and t < 18 * 60) or (j == 4 and t >= 17 * 60):
        return False
    return not (17 * 60 <= t < 18 * 60)


def alerte(nom, depart, prix, secondes, delai):
    pts = prix - depart
    couleur = "🟢" if pts > 0 else "🔴"
    sens = "HAUSSE" if pts > 0 else "BAISSE"
    duree = f"{secondes / 60:.0f} min" if secondes >= 90 else f"{secondes:.0f} s"
    retard = f"\n<i>⚠️ cours retardé d'environ {delai // 60 if delai >= 60 else delai} min</i>" if delai else ""
    V.telegram(f"⚡{couleur}{couleur} <b>{sens} RAPIDE DU {V.esc(nom.upper())}</b> {couleur}{couleur}⚡\n\n"
               f"<b>{pts:+.1f} points en {duree}</b>\n"
               f"{depart:,.2f} → <b>{prix:,.2f}</b> ({pts / depart * 100:+.2f} %)\n"
               f"<code>{datetime.now(V.TZ):%H:%M:%S} · {V.esc(nom)}</code>{retard}", son=True)


def surveiller():
    fin = time.time() + C["duree_min"] * 60
    fenetre = C["minutes"] * 60
    hist, actuel, derniere = deque(), None, None
    while time.time() < fin:
        maintenant = datetime.now(V.TZ)
        if V.en_shabbat(maintenant) or not marche_ouvert(maintenant):
            hist.clear()
            time.sleep(60)
            continue
        sym, nom = source(maintenant)
        if sym != actuel:            # changement SPX ↔ futures : on repart de zéro
            hist.clear()
            actuel = sym
        try:
            meta = V.meta_yahoo(sym)
            prix = float(meta["regularMarketPrice"])
            delai = int(meta.get("exchangeDataDelayedBy") or 0)
        except Exception as e:
            print("Cours indisponible :", e)
            time.sleep(C["intervalle_s"])
            continue
        t = time.time()
        hist.append((t, prix))
        while hist and t - hist[0][0] > fenetre:
            hist.popleft()
        bas = min(hist, key=lambda x: x[1])
        haut = max(hist, key=lambda x: x[1])
        depart = None
        if prix - bas[1] >= C["points"]:
            depart = bas
        elif haut[1] - prix >= C["points"]:
            depart = haut
        # Après une alerte : silence pendant "pause_min", sauf si le marché a encore bougé de 20 points
        if depart and derniere and t - derniere[0] < C["pause_min"] * 60 and abs(prix - derniere[1]) < C["points"]:
            depart = None
        if depart:
            alerte(nom, depart[1], prix, t - depart[0], delai)
            derniere = (t, prix)
            hist.clear()
            hist.append((t, prix))
        else:
            print(f"{maintenant:%H:%M:%S} {nom} {prix:,.2f}  (fenêtre {bas[1]:,.2f} – {haut[1]:,.2f})")
        time.sleep(C["intervalle_s"])


if __name__ == "__main__":
    surveiller()
