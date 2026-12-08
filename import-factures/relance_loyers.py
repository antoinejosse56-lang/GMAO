"""
Relance automatique du loyer du mois en cours (decision du 08/12/2026).

 - A partir du 18 : le proprietaire recoit la liste des locataires qui seront relances, pour saisir dans GMAO
   les paiements et remises arrives entre-temps ;
 - A partir du 20 (jusqu'au 25) : mail au locataire si RIEN n'est saisi de sa part pour le mois, meme si la CAF
   a paye. Jamais sans que la liste soit partie au moins 24 h avant.

Pas de mail au locataire : paiement partiel de sa part (signale dans la liste), avance qui couvre le mois,
remise, mois d'entree ou de depart, case « relance » decochee dans la fiche (tenants.relance_loyer = false).
Un seul mail par locataire et par mois (memorise dans tenants.loyer_relance, note AVANT l'envoi et retire si
Brevo refuse). Envoi entre 9h et 19h, copie cachee a l'expediteur. Ne lit que rent_payments, n'y ecrit jamais.

Tourne a chaque passage horaire (nas/run_all.sh) ou a la main :
  python relance_loyers.py                              -> envoie ce qui est du
  python relance_loyers.py --essai                      -> affiche seulement, n'envoie et n'ecrit rien
  python relance_loyers.py --essai --date 2026-12-20    -> simule ce jour-la
"""
import base64
import calendar
import html
import re
import sys
from datetime import date, datetime, timedelta

import requests

import lodgify_api as L
import relance_assurances as A
from check_calendriers import sb_get_config

JOUR_LISTE, JOUR_RELANCE, DERNIER_JOUR = 18, 20, 25
DELAI_APRES_LISTE = timedelta(hours=23, minutes=30)  # passage horaire : « 24 h » sans rater l'heure
MOIS = ["Janvier", "Février", "Mars", "Avril", "Mai", "Juin", "Juillet", "Août", "Septembre", "Octobre",
        "Novembre", "Décembre"]
DEBUT_SOLDE = date(2026, 1, 1)  # tenants.dette = solde a cette date (voir calcDetteLigne dans index.html)
SITE = "https://antoinejosse56-lang.github.io/GMAO/"


def log(msg):
    print(f"[relance-loyers] {msg}")


def euros(n):
    return f"{n:,.2f}".replace(",", " ").replace(".", ",") + " €"


def de_mois(jour):
    nom = MOIS[jour.month - 1].lower()
    return ("d’" if nom[0] in "ao" else "de ") + f"{nom} {jour.year}"


def nombre(v):
    return float(v or 0)


def loyer_mensuel(t):
    brut = nombre(t.get("loyer_ref")) + nombre(t.get("charges"))
    return round(brut * (1.2 if t.get("type_bail") == "commercial" else 1), 2)


def solde_avant(t, paiements, jour):
    """Ce que le locataire devait (positif) ou avait d'avance (negatif) avant le mois en cours.
    Meme calcul que calcDetteLigne dans index.html."""
    entree = date.fromisoformat(t["date_entree"][:10]) if t.get("date_entree") else None
    debut = entree if entree and entree > DEBUT_SOLDE else DEBUT_SOLDE
    solde = round(nombre(t.get("dette")), 2)
    an, mois = debut.year, debut.month
    while (an, mois) < (jour.year, jour.month):
        p = next((x for x in paiements if x["annee"] == an and x["mois"] == MOIS[mois - 1]), None) or {}
        jours = calendar.monthrange(an, mois)[1]
        premier = entree.day if entree and (entree.year, entree.month) == (an, mois) else 1
        part = min(1, max(0, jours - premier + 1) / jours)
        du = max(0, round(loyer_mensuel(t) * part - nombre(p.get("remise")), 2))
        solde = round(solde + du - nombre(p.get("locataire_part")) - nombre(p.get("caf")), 2)
        an, mois = (an + 1, 1) if mois == 12 else (an, mois + 1)
    return solde


def situation(t, paiements, jour):
    """(« relance » | « partiel » | None, montant restant a la charge du locataire, CAF deduite)."""
    premier = jour.replace(day=1).isoformat()
    dernier = jour.replace(day=calendar.monthrange(jour.year, jour.month)[1]).isoformat()
    if nombre(t.get("loyer_ref")) <= 0:
        return None, 0, 0
    if t.get("date_entree") and t["date_entree"][:10] >= premier:  # mois d'entree (ou pas encore la)
        return None, 0, 0
    if t.get("date_sortie") and t["date_sortie"][:10] <= dernier:  # mois de depart ou deja parti
        return None, 0, 0
    mois = [x for x in paiements if x["annee"] == jour.year and x["mois"] == MOIS[jour.month - 1]]
    verse = sum(nombre(x.get("locataire_part")) for x in mois)
    remise = max((nombre(x.get("remise")) for x in mois), default=0)
    caf = max((nombre(x.get("caf")) for x in mois), default=0)
    if not caf and t.get("caf"):
        # CAF pas encore arrivee : on deduit le dernier montant connu plutot que de le reclamer au locataire
        passes = [x for x in paiements if nombre(x.get("caf")) > 0
                  and (x["annee"], MOIS.index(x["mois"]) + 1) < (jour.year, jour.month)]
        if passes:
            caf = nombre(max(passes, key=lambda x: (x["annee"], MOIS.index(x["mois"]))).get("caf"))
    avance = max(0, -solde_avant(t, paiements, jour))
    reste = round(loyer_mensuel(t) - remise - caf - avance, 2)
    if reste <= 1 or verse >= reste - 1:
        return None, 0, caf
    if verse > 0:
        return "partiel", round(reste - verse, 2), caf
    return "relance", reste, caf


def expediteur(t):
    return A.SAVADUR if A.est_savadur(t.get("logement")) else A.PERSO


def pieces_savadur():
    """RIB en piece jointe : l'image du pied de page des documents SAVADUR, lue dans le site GMAO
    (une seule source, a jour si le compte change)."""
    r = requests.get(SITE + "index.html", timeout=60)
    r.raise_for_status()
    m = re.search(r"PIED_SAVADUR_B64 = 'data:image/png;base64,([A-Za-z0-9+/=]+)'", r.text)
    if not m or not base64.b64decode(m.group(1)).startswith(b"\x89PNG"):
        raise RuntimeError("RIB introuvable sur le site GMAO")
    return [{"name": "RIB-J-A-SAVADUR.png", "content": m.group(1)}]


def message(t, jour, montant, caf, pieces):
    exp = expediteur(t)
    savadur = exp is A.SAVADUR
    if caf:
        precision = "restant à votre charge après la CAF"
    elif t.get("type_bail") == "commercial":
        precision = "TTC, charges comprises"
    else:
        precision = "charges comprises"
    paragraphes = [
        f"Bonjour {t.get('nom') or ''},",
        f"Sauf erreur de notre part, nous n'avons pas encore reçu votre loyer {de_mois(jour)}, "
        f"soit {euros(montant)} {precision}.",
        "Si vous venez de le régler, ne tenez pas compte de ce message. Sinon, merci de le faire dès que possible "
        "ou de nous indiquer la date prévue.",
        f"Cordialement,\n{'J&A SAVADUR' if savadur else 'Antoine JOSSE'}\n{A.TELEPHONE}",
    ]
    if savadur:
        paragraphes.append("Notre RIB est joint à ce message.")
    corps = "".join("<p>" + html.escape(p, quote=False).replace("\n", "<br>") + "</p>" for p in paragraphes)
    entete = (f"<p><img src='{SITE}logo-savadur.png' alt='J&amp;A SAVADUR' width='260' "
              "style='max-width:100%;height:auto'></p>") if savadur else ""
    msg = {
        "sender": exp,
        "replyTo": exp,
        "to": [{"email": t["email"].strip(), "name": t.get("nom") or t["email"].strip()}],
        "bcc": [{"email": exp["email"]}],
        "subject": f"Rappel – loyer {de_mois(jour)}",
        "htmlContent": f"<div style='font-family:Arial,sans-serif;font-size:14px;color:#222'>{entete}{corps}</div>",
    }
    if savadur and pieces:
        msg["attachment"] = pieces
    return msg


def liste_proprietaire(exp, jour, prevus, partiels, exclus):
    """Le mail du 18 : qui sera relance, et ce qu'il faut saisir pour l'eviter."""
    ligne = lambda t, m: f"<li>{html.escape(t.get('nom') or '')} ({html.escape(A.adresse(t))}) : {euros(m)}</li>"
    quand = max(JOUR_RELANCE, jour.day + 1)
    corps = [f"<p>Loyer {de_mois(jour)} : <b>à partir du {quand}</b>, un mail de rappel partira aux locataires "
             "ci-dessous si rien n'est saisi de leur part.</p>",
             "<ul>" + "".join(ligne(t, m) for t, m in prevus) + "</ul>",
             "<p>Pour éviter un mail inutile, saisissez dans GMAO les paiements et les remises déjà arrivés.</p>"]
    if partiels:
        corps.append("<p>Paiement partiel, pas de mail automatique :</p><ul>" + "".join(ligne(t, m) for t, m in partiels) + "</ul>")
    if exclus:
        corps.append("<p>Relance désactivée dans la fiche :</p><ul>" + "".join(ligne(t, m) for t, m in exclus) + "</ul>")
    return {"sender": exp, "to": [{"email": exp["email"]}],
            "subject": f"GMAO : {len(prevus)} rappel(s) de loyer prévu(s) à partir du {quand}",
            "htmlContent": "<div style='font-family:Arial,sans-serif;font-size:14px'>" + "".join(corps) + "</div>"}


def lire_tout(table, **params):
    lignes, debut = [], 0
    while True:
        r = requests.get(f"{L.SUPABASE_URL}/rest/v1/{table}", params=params,
                         headers={**L.SB, "Range-Unit": "items", "Range": f"{debut}-{debut + 999}"}, timeout=60)
        r.raise_for_status()
        lot = r.json()
        lignes += lot
        if len(lot) < 1000:
            return lignes
        debut += 1000


def lire_donnees():
    """(locataires actifs, paiements par locataire). None tant que les colonnes ne sont pas creees."""
    try:
        tenants = lire_tout("tenants", select="id,nom,logement,email,type_bail,loyer_ref,charges,caf,dette,"
                            "date_entree,date_sortie,relance_loyer,loyer_relance", actif="not.is.false", order="logement,id")
    except requests.HTTPError as e:
        if e.response.status_code == 400 and ("relance_loyer" in e.response.text or "loyer_relance" in e.response.text):
            return None
        raise
    paiements = {}
    for p in lire_tout("rent_payments", select="id,tenant_id,annee,mois,locataire_part,caf,remise",
                       annee=f"gte.{DEBUT_SOLDE.year}", order="created_at,id"):
        paiements.setdefault(p["tenant_id"], []).append(p)
    return tenants, paiements


def memoriser(tenant_id, valeur):
    r = requests.patch(f"{L.SUPABASE_URL}/rest/v1/tenants", params={"id": f"eq.{tenant_id}"},
                       headers=L.SB_W, json={"loyer_relance": valeur}, timeout=30)
    r.raise_for_status()
    if len(r.json()) != 1:
        raise RuntimeError("fiche locataire non mise a jour")


def envoyer(cle, msg):
    try:
        return A.poster(cle, msg)
    except requests.ConnectionError as e:
        log(f"ERREUR : Brevo injoignable ({type(e).__name__}).")
        return False


def trier(tenants, paiements, jour):
    """(a relancer, partiels, exclus) : listes de (locataire, montant, caf)."""
    prevus, partiels, exclus = [], [], []
    for t in tenants:
        etat, montant, caf = situation(t, paiements.get(t["id"], []), jour)
        if not etat:
            continue
        if t.get("relance_loyer") is False:
            exclus.append((t, montant, caf))
        elif etat == "partiel":
            partiels.append((t, montant, caf))
        else:
            prevus.append((t, montant, caf))
    return prevus, partiels, exclus


def memoire_du_mois(t, jour):
    mois = jour.strftime("%Y-%m")
    m = t.get("loyer_relance") or {}
    return m if m.get("mois") == mois else {"mois": mois}


def traiter(tenants, paiements, maintenant, essai=False):
    """Envoie ce qui est du. Renvoie le nombre d'echecs."""
    jour = maintenant.date()
    prevus, partiels, exclus = trier(tenants, paiements, jour)
    if essai:
        log(f"Situation au {jour.strftime('%d/%m/%Y')} (rien n'est envoye ni ecrit) :")
        for titre, liste in (("rappel prevu", prevus), ("partiel, pas de mail", partiels), ("desactive", exclus)):
            for t, montant, caf in liste:
                joignable = "" if A.adresse_utilisable(t) else "  (PAS D'ADRESSE UTILISABLE)"
                log(f"  {titre:22} {t['nom']:24} {euros(montant):>12}{' apres CAF' if caf else ''}{joignable}")
        return 0
    if not JOUR_LISTE <= jour.day <= DERNIER_JOUR or not A.HEURE_DEBUT <= maintenant.hour < A.HEURE_FIN:
        log(f"{len(prevus)} loyer(s) non saisi(s) : envois du {JOUR_LISTE} au {DERNIER_JOUR}, de {A.HEURE_DEBUT}h a {A.HEURE_FIN}h.")
        return 0
    cle = sb_get_config("brevo_api_key")
    if not cle:
        log("ERREUR : pas de cle Brevo, rien n'est envoye.")
        return 1
    echecs = 0

    # 1) la liste au proprietaire, une fois par mois et par locataire
    nouveaux = [(t, m, c) for t, m, c in prevus if A.adresse_utilisable(t) and not memoire_du_mois(t, jour).get("liste")]
    for exp in (A.SAVADUR, A.PERSO):
        lot = [(t, m) for t, m, _ in nouveaux if expediteur(t) is exp]
        if not lot:
            continue
        mail = liste_proprietaire(exp, jour, lot, [(t, m) for t, m, _ in partiels if expediteur(t) is exp],
                                  [(t, m) for t, m, _ in exclus if expediteur(t) is exp])
        if not envoyer(cle, mail):
            echecs += 1
            continue
        for t, _ in lot:
            memoriser(t["id"], {**memoire_du_mois(t, jour), "liste": maintenant.isoformat(timespec="seconds")})
        log(f"Liste envoyee ({exp['name']}) : {len(lot)} locataire(s).")

    # 2) les rappels : seulement a ceux annonces depuis la veille
    if jour.day < JOUR_RELANCE:
        return echecs
    pieces = None
    for t, montant, caf in prevus:
        m = memoire_du_mois(t, jour)
        if not A.adresse_utilisable(t) or not m.get("liste") or m.get("rappel"):
            continue
        if maintenant - datetime.fromisoformat(m["liste"]) < DELAI_APRES_LISTE:
            continue
        try:
            if expediteur(t) is A.SAVADUR and pieces is None:
                pieces = pieces_savadur()
            # note AVANT l'envoi : si l'ecriture echoue, rien ne part (jamais deux fois le meme mail)
            memoriser(t["id"], {**m, "rappel": maintenant.isoformat(timespec="seconds"), "montant": montant})
            if envoyer(cle, message(t, jour, montant, caf, pieces)):
                log(f"Rappel envoye : {t['nom']} ({euros(montant)}).")
            else:
                memoriser(t["id"], m)
                echecs += 1
        except Exception as e:
            log(f"ERREUR {t.get('nom')} : {e}")
            echecs += 1
    return echecs


def main():
    essai = "--essai" in sys.argv
    maintenant = datetime.now()
    if "--date" in sys.argv:
        if not essai:
            log("--date ne s'utilise qu'avec --essai.")
            return 2
        maintenant = datetime.combine(date.fromisoformat(sys.argv[sys.argv.index("--date") + 1]), datetime.min.time()).replace(hour=10)
    donnees = lire_donnees()
    if donnees is None:
        log("Colonnes tenants.relance_loyer / loyer_relance absentes : rien a faire.")
        return 0
    return 1 if traiter(*donnees, maintenant, essai=essai) else 0


if __name__ == "__main__":
    sys.exit(main())
