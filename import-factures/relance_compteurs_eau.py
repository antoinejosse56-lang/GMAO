"""
Mail mensuel « photo du compteur d'eau » aux locataires qui ont leur propre compteur (decision du 15/12/2026).

 - Destinataires : locataires actifs qui ont un compteur d'eau enregistre a leur nom dans GMAO (table compteurs,
   tenant_id), sauf ceux de EXCLUS_NOMS (Julie Coiffure) ; adresse mail utilisable obligatoire ;
 - Automatique : du 15 au 20 de chaque mois, entre 9h et 19h, un seul mail par locataire et par mois
   (memorise dans app_config, cle releve_eau_envoye, note AVANT l'envoi et retire si Brevo refuse) ;
 - Le mail precise que la facture sera envoyee ensuite par mail et qu'elle sera a regler ;
 - Copie cachee a l'expediteur (J&A SAVADUR pour Dubail). Ne lit que tenants et compteurs.

Usage :
  python relance_compteurs_eau.py                       -> envoie ce qui est du (15 au 20, 9h-19h)
  python relance_compteurs_eau.py --essai               -> affiche seulement, n'envoie et n'ecrit rien
  python relance_compteurs_eau.py --maintenant [--sauf COUNDOUL ...]
                                                        -> envoie tout de suite (hors calendrier), en
                                                           sautant les locataires dont le nom contient un des mots
"""
import html
import json
import sys
from datetime import datetime

import requests

import lodgify_api as L
import relance_assurances as A
from check_calendriers import sb_get_config, sb_set_config
from relance_loyers import SITE, de_mois, expediteur

JOUR_DEBUT, JOUR_FIN = 15, 20
EXCLUS_NOMS = ("julie coiffure",)
CLE_MEMOIRE = "releve_eau_envoye"
# Pas de mail ce mois-la a ces locataires (demande du 15/12/2026 : COUNDOUL vient d'entrer, pas de mail en decembre)
SAUF_CE_MOIS = {"2026-12": ("coundoul",)}


def log(msg):
    print(f"[releve-eau] {msg}")


def destinataires(sauf=()):
    """Locataires actifs avec un compteur d'eau a leur nom, adresse utilisable, hors exclusions."""
    compteurs = requests.get(f"{L.SUPABASE_URL}/rest/v1/compteurs", headers=L.SB, timeout=60,
                             params={"select": "tenant_id,type", "tenant_id": "not.is.null"})
    compteurs.raise_for_status()
    avec_compteur = {c["tenant_id"] for c in compteurs.json() if (c.get("type") or "").lower().startswith("eau")}
    tenants = requests.get(f"{L.SUPABASE_URL}/rest/v1/tenants", headers=L.SB, timeout=60,
                           params={"select": "id,nom,logement,email,actif", "actif": "eq.true", "order": "logement"})
    tenants.raise_for_status()
    sortie = []
    for t in tenants.json():
        nom = (t.get("nom") or "").lower()
        if t["id"] not in avec_compteur or any(x in nom for x in EXCLUS_NOMS):
            continue
        if any(s.lower() in nom for s in sauf):
            continue
        sortie.append(t)
    return sortie


def message(t):
    exp = expediteur(t)
    savadur = exp is A.SAVADUR
    paragraphes = [
        f"Bonjour {t.get('nom') or ''},",
        "Pour le suivi de votre consommation d'eau, merci de nous envoyer, en répondant à ce message, "
        "une photo de votre compteur d'eau prise aujourd'hui, avec l'index bien lisible.",
        "La facture correspondant à votre consommation vous sera ensuite envoyée par mail ; elle sera à régler.",
        f"Cordialement,\n{'J&A SAVADUR' if savadur else 'Antoine JOSSE'}\n{A.TELEPHONE}",
    ]
    corps = "".join("<p>" + html.escape(p, quote=False).replace("\n", "<br>") + "</p>" for p in paragraphes)
    entete = (f"<p><img src='{SITE}logo-savadur.png' alt='J&amp;A SAVADUR' width='260' "
              "style='max-width:100%;height:auto'></p>") if savadur else ""
    return {
        "sender": exp,
        "replyTo": exp,
        "to": [{"email": t["email"].strip(), "name": t.get("nom") or t["email"].strip()}],
        "bcc": [{"email": exp["email"]}],
        "subject": "Relevé de votre compteur d'eau",
        "htmlContent": f"<div style='font-family:Arial,sans-serif;font-size:14px;color:#222'>{entete}{corps}</div>",
    }


def memoire(mois):
    brut = sb_get_config(CLE_MEMOIRE)
    try:
        m = json.loads(brut) if brut else {}
    except ValueError:
        m = {}
    return m if m.get("mois") == mois else {"mois": mois, "ids": []}


def main():
    essai = "--essai" in sys.argv
    maintenant_force = "--maintenant" in sys.argv
    sauf = ()
    if "--sauf" in sys.argv:
        i = sys.argv.index("--sauf") + 1
        sauf = tuple(a for a in sys.argv[i:] if not a.startswith("--"))
    now = datetime.now()
    mois = now.strftime("%Y-%m")
    cibles = destinataires(sauf + SAUF_CE_MOIS.get(mois, ()))
    mem = memoire(mois)
    a_faire = [t for t in cibles if t["id"] not in mem["ids"]]
    if essai:
        log(f"Rien n'est envoye ni ecrit. Mois {mois} :")
        for t in cibles:
            etat = "deja envoye" if t["id"] in mem["ids"] else ("a envoyer" if A.adresse_utilisable(t) else "PAS D'ADRESSE UTILISABLE")
            log(f"  {etat:26} {t['nom']} ({t['logement']})")
        return 0
    if not maintenant_force and not (JOUR_DEBUT <= now.day <= JOUR_FIN and A.HEURE_DEBUT <= now.hour < A.HEURE_FIN):
        return 0
    cle = sb_get_config("brevo_api_key")
    if not cle:
        log("ERREUR : pas de cle Brevo, rien n'est envoye.")
        return 1
    echecs = 0
    for t in a_faire:
        if not A.adresse_utilisable(t):
            log(f"PAS D'ADRESSE UTILISABLE : {t['nom']}")
            echecs += 1
            continue
        try:
            sb_set_config(CLE_MEMOIRE, json.dumps({"mois": mois, "ids": mem["ids"] + [t["id"]]}))  # note AVANT l'envoi
            if A.poster(cle, message(t)):
                mem["ids"].append(t["id"])
                log(f"Mail envoye : {t['nom']}.")
            else:
                sb_set_config(CLE_MEMOIRE, json.dumps(mem))
                echecs += 1
        except Exception as e:
            log(f"ERREUR {t.get('nom')} : {e}")
            sb_set_config(CLE_MEMOIRE, json.dumps(mem))
            echecs += 1
    return 1 if echecs else 0


if __name__ == "__main__":
    sys.exit(main())
