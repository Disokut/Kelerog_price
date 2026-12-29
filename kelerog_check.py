"""
Tracker leskamas.com (lancé une fois par exécution, par GitHub Actions) :

1. VENTE   : prix de rachat de Kelerog (page « Vendre des kamas »).
2. ECHANGE : taux d'échange Kelerog -> Tiliwan, recalculé comme le fait le site
             (bloc JSON <script id="kx-ex-config"> + formule de exchange.js).
3. PANNE   : alerte si une des deux pages ne peut plus être lue plusieurs fois de suite.

Les changements sont envoyés sur ntfy (secret NTFY_TOPIC). L'état est gardé dans state.json.
"""

import json
import math
import os
import re
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

URL_VENTE = "https://www.leskamas.com/vendre-des-kamas.html"
URL_ECHANGE = "https://www.leskamas.com/echange-de-kamas.html"

SERVEUR = "Kelerog"          # serveur suivi côté vente
PAYE = "Kelerog"             # échange : serveur que vous payez
RECOIT = "Tiliwan"           # échange : serveur que vous recevez

ETAT = "state.json"
SEUIL_ECHECS = 3             # nb d'échecs consécutifs avant alerte de panne
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")  # fourni par les Secrets GitHub

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "fr-FR,fr;q=0.9",
}

NOMBRE = re.compile(r"\d[\d.,]*")
MOT = re.compile(r"[A-Za-zÀ-ÿ]+")


# ---------------------------------------------------------------- parsing
def nombre(s):
    m = NOMBRE.search(s)
    if not m:
        raise ValueError(f"pas de nombre dans {s!r}")
    return float(m.group(0).replace(",", "."))


def parser_vente(html):
    """Ligne <th scope="row">Kelerog</th> + 6 <td> du tableau des prix."""
    soup = BeautifulSoup(html, "html.parser")
    ligne = None
    for th in soup.find_all("th", attrs={"scope": "row"}):
        if th.get_text(strip=True).lower() == SERVEUR.lower():
            ligne = th.find_parent("tr")
            break
    if ligne is None:
        return None
    cellules = [td.get_text(" ", strip=True) for td in ligne.find_all("td")]
    if len(cellules) < 6:
        return None
    mot = MOT.search(cellules[5])
    return {
        "prix1": nombre(cellules[0]),
        "prix2": nombre(cellules[1]),
        "dhs": f"{nombre(cellules[3]):.3f}",
        "statut": mot.group(0) if mot else "?",
    }


def taux_echange(p, r, params):
    """Même calcul que exchange.js : min(fee*vente_payé/vente_reçu, k*achat_payé/achat_reçu)."""
    return min(
        params["fee"] * p["sell"] / r["sell"],
        params["k"] * p["buy"] / r["buy"],
    )


def parser_echange(html):
    """Lit le JSON <script id="kx-ex-config"> et calcule le taux PAYE -> RECOIT."""
    soup = BeautifulSoup(html, "html.parser")
    balise = soup.find("script", id="kx-ex-config")
    if balise is None:
        return None
    cfg = json.loads(balise.string or balise.get_text())
    serveurs = cfg.get("servers", {})
    if PAYE not in serveurs or RECOIT not in serveurs:
        return None
    f = taux_echange(serveurs[PAYE], serveurs[RECOIT], cfg["params"])
    return {
        "taux": math.floor(f * 10000) / 10000,   # affiché par le site (4 décimales, tronqué)
        "pour_100": round(100 * f * 100) / 100,  # kamas reçus pour 100 M payés
        "vente_paye": serveurs[PAYE]["sell"],
        "achat_paye": serveurs[PAYE]["buy"],
        "vente_recu": serveurs[RECOIT]["sell"],
        "achat_recu": serveurs[RECOIT]["buy"],
        "fee": cfg["params"]["fee"],
        "k": cfg["params"]["k"],
    }


# ---------------------------------------------------------------- réseau
def telecharger(url):
    r = requests.get(url, headers=HEADERS, timeout=20)
    r.raise_for_status()
    return r.text


def notifier(titre, message, tag, priorite="high"):
    print(f"NOTIF : {titre} -> {message}")
    if not NTFY_TOPIC:
        print("NTFY_TOPIC absent : notification non envoyée.")
        return
    try:
        requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={"Title": titre.encode("utf-8"), "Tags": tag, "Priority": priorite},
            timeout=15,
        )
    except Exception as e:
        print("Erreur ntfy :", e)


# ---------------------------------------------------------------- état
def charger_etat():
    try:
        with open(ETAT, encoding="utf-8") as f:
            etat = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        etat = {}
    if "prix1" in etat:  # ancien format : le relevé « vente » était à la racine
        etat = {"vente": etat}
    etat.setdefault("echecs", {})
    return etat


def sauver_etat(etat):
    with open(ETAT, "w", encoding="utf-8") as f:
        json.dump(etat, f, indent=2, ensure_ascii=False)


# ---------------------------------------------------------------- messages
def resume_vente(p):
    return (
        f"{SERVEUR} : {p['prix1']}€/M (2e prix : {p['prix2']}€/M) "
        f"| {p['dhs']} Dhs/M | statut : {p['statut']}"
    )


def fr(x):
    """1.0025 -> '1,0025' ; 100.5 -> '100,5'."""
    return f"{x:.4f}".rstrip("0").rstrip(".").replace(".", ",")


def message_echange(ancien, p):
    return f"1 M {PAYE} → {fr(p['taux'])} M {RECOIT} (avant : {fr(ancien['taux'])})"


def resume_echange(p):
    return f"1 M {PAYE} -> {fr(p['taux'])} M {RECOIT}"


# ---------------------------------------------------------------- une source
def suivre(nom, url, parser, etat, heure):
    """Lit une page ; gère le compteur d'échecs. Renvoie le relevé ou None."""
    echecs = etat["echecs"]
    erreur = None
    p = None
    try:
        p = parser(telecharger(url))
        if p is None:
            erreur = "élément introuvable (format de la page changé ?)"
    except Exception as e:
        erreur = f"{type(e).__name__}: {e}"

    if erreur is None:
        if echecs.get(nom, 0) >= SEUIL_ECHECS:
            notifier(f"Tracker {nom} : rétabli", f"La page {nom} est de nouveau lisible.", "white_check_mark")
        echecs[nom] = 0
        return p

    echecs[nom] = echecs.get(nom, 0) + 1
    print(f"[{heure}] {nom} : échec {echecs[nom]} -> {erreur}")
    if echecs[nom] == SEUIL_ECHECS:  # une seule alerte par panne
        notifier(
            f"Tracker {nom} : en panne",
            f"{SEUIL_ECHECS} échecs de suite sur {url}\n{erreur}",
            "rotating_light",
        )
    return None


def main():
    heure = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    etat = charger_etat()
    avant = json.dumps(etat, sort_keys=True)

    # --- vente
    p = suivre("vente", URL_VENTE, parser_vente, etat, heure)
    if p is not None:
        ancien = etat.get("vente")
        if ancien is None:
            print(f"[{heure}] vente : premier relevé -> {resume_vente(p)}")
        elif p["prix1"] > ancien["prix1"]:
            notifier(f"{SERVEUR} : prix en hausse",
                     f"{ancien['prix1']}€/M -> {p['prix1']}€/M\n{resume_vente(p)}", "arrow_up")
        elif p["prix1"] < ancien["prix1"]:
            notifier(f"{SERVEUR} : prix en baisse",
                     f"{ancien['prix1']}€/M -> {p['prix1']}€/M\n{resume_vente(p)}", "arrow_down")
        elif p["prix2"] != ancien["prix2"] or p["statut"] != ancien["statut"]:
            notifier(f"{SERVEUR} : changement", resume_vente(p), "information_source")
        else:
            print(f"[{heure}] vente : inchangé -> {resume_vente(p)}")
        etat["vente"] = p

    # --- échange
    e = suivre("echange", URL_ECHANGE, parser_echange, etat, heure)
    if e is not None:
        ancien = etat.get("echange")
        if ancien is None or "taux" not in ancien:
            print(f"[{heure}] échange : premier relevé -> {resume_echange(e)}")
        elif ancien["taux"] != e["taux"]:
            notifier(f"Échange {PAYE} → {RECOIT} : nouveau taux",
                     message_echange(ancien, e), "currency_exchange")
        else:
            print(f"[{heure}] échange : inchangé -> {resume_echange(e)}")
        etat["echange"] = e

    if json.dumps(etat, sort_keys=True) != avant:
        sauver_etat(etat)


if __name__ == "__main__":
    main()
