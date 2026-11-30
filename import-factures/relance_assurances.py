"""
Mail automatique aux locataires a l'echeance de leur assurance (colonne tenants.assurance_fin, saisie dans la
fiche locataire de GMAO).

 - PREAVIS : a partir de 15 jours avant l'echeance (jusqu'au jour meme) ;
 - RELANCE : a partir de 8 jours apres l'echeance si la date n'a pas change (rien au-dela de 30 jours de plus :
   une ancienne date saisie apres coup ne declenche aucun mail).

Chaque mail part UNE SEULE FOIS pour une date d'echeance donnee (memorise dans tenants.assurance_relance, note
AVANT l'envoi et retire si Brevo refuse). Une nouvelle date d'echeance relance le cycle. Envoi entre 9h et 19h,
avec copie cachee a l'expediteur : SAVADUR pour les biens Dubail / SAVADUR, adresse personnelle pour les autres.
Locataire sans date, parti ou inactif : rien. Adresse absente ou egale a celle du proprietaire : aucun mail au
locataire, une alerte au proprietaire.

Tourne a chaque passage horaire (nas/run_all.sh) ou a la main :
  python relance_assurances.py                              -> envoie ce qui est du
  python relance_assurances.py --essai                      -> affiche seulement, n'envoie et n'ecrit rien
  python relance_assurances.py --essai --date 2027-11-12    -> simule ce jour-la

Mail d'essai reel, envoye UNIQUEMENT a SAVADUR (jamais a un locataire) : creer un fichier envoyer_essai.txt a
cote du script (par exemple dans le dossier du NAS) ; il est supprime des que Brevo a accepte le mail.
"""
import html
import os
import re
import sys
from datetime import date, datetime, timedelta

import requests

import lodgify_api as L
from check_calendriers import sb_get_config

PREAVIS_JOURS = 15
RELANCE_JOURS = 8
RELANCE_FENETRE = 30
HEURE_DEBUT, HEURE_FIN = 9, 19
TELEPHONE = "06 30 37 06 88"
SAVADUR = {"name": "J&A SAVADUR", "email": "savadur56@gmail.com"}
PERSO = {"name": "Antoine JOSSE", "email": "antoinejosse56@gmail.com"}
ADRESSES_PROPRIETAIRE = {SAVADUR["email"], PERSO["email"]}
DEMANDE_ESSAI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "envoyer_essai.txt")


def log(msg):
    print(f"[relance-assurances] {msg}")


def fr(iso):
    return date.fromisoformat(iso).strftime("%d/%m/%Y")


def est_savadur(logement):
    # meme regle que dubailFilter dans index.html (quittances, baux)
    s = (logement or "").lower()
    return "dubail" in s or "savadur" in s


def est_commercial(t):
    return (t.get("type_bail") or "habitation") != "habitation"


def adresse(t):
    """Ligne d'adresse du logement, a partir du champ 'logement' de GMAO."""
    morceaux = [m.strip() for m in (t.get("logement") or "").split("—") if m.strip()]
    if not morceaux:
        return ""
    if "dubail" in morceaux[0].lower():
        base, reste = "26 rue Général Dubail, Lorient", morceaux[1:]
    else:
        nom = morceaux[0].title()
        base, reste = nom[:1].lower() + nom[1:] + ", Lorient", morceaux[1:]
    precisions = []
    for m in reste:
        etage = re.match(r"^(\d+(?:er|ère|ème|e))\s+(gauche|droite)$", m, re.I)
        if etage:
            precisions.append(f"{etage.group(1)} étage {etage.group(2).lower()}")
        elif est_commercial(t):
            precisions.append("local restaurant" if m.lower() == "resto" else f"local {m}")
        else:
            precisions.append(m)
    return ", ".join([base] + precisions)


def message(t, etape):
    """Message Brevo complet pour ce locataire ('preavis' ou 'relance')."""
    expediteur = SAVADUR if est_savadur(t.get("logement")) else PERSO
    commercial = est_commercial(t)
    quoi = "assurance multirisque professionnelle" if commercial else "assurance habitation"
    lieu = "local" if commercial else "logement"
    fin = fr(t["assurance_fin"])
    ou = adresse(t)
    ou = f" ({ou})" if ou else ""
    if etape == "preavis":
        sujet = f"Votre {quoi} arrive à échéance le {fin}"
        paragraphes = [
            "Bonjour,",
            f"L'attestation d'assurance de votre {lieu}{ou} arrive à échéance le {fin}.\n"
            "Merci de nous transmettre la nouvelle attestation avant cette date, en répondant simplement à ce mail.\n"
            "Si vous venez de nous l'envoyer, ne tenez pas compte de ce message.",
        ]
    else:
        sujet = f"Relance : votre {quoi} est arrivée à échéance le {fin}"
        paragraphes = [
            "Bonjour,",
            f"Sauf erreur de notre part, l'attestation d'assurance de votre {lieu}{ou} est arrivée à échéance le {fin}.\n"
            "Merci de nous la transmettre sous 15 jours, en répondant simplement à ce mail.",
        ]
    signature = "Antoine JOSSE, gérant, SCI J&A SAVADUR" if expediteur is SAVADUR else "Antoine JOSSE"
    paragraphes.append(f"Cordialement,\n{signature}\n{TELEPHONE}")
    corps = "".join("<p>" + html.escape(p, quote=False).replace("\n", "<br>") + "</p>" for p in paragraphes)
    return {
        "sender": expediteur,
        "replyTo": expediteur,
        "to": [{"email": t["email"].strip(), "name": t.get("nom") or t["email"].strip()}],
        "bcc": [{"email": expediteur["email"]}],
        "subject": sujet,
        "htmlContent": f"<div style='font-family:Arial,sans-serif;font-size:14px;color:#222'>{corps}</div>",
    }


def etape_du_jour(fin_iso, jour):
    reste = (date.fromisoformat(fin_iso) - jour).days
    if 0 <= reste <= PREAVIS_JOURS:
        return "preavis"
    if -(RELANCE_JOURS + RELANCE_FENETRE) <= reste <= -RELANCE_JOURS:
        return "relance"
    return None


def a_faire(tenants, jour):
    """Liste des (locataire, etape, memoire) pour lesquels un mail est du aujourd'hui."""
    out = []
    for t in tenants:
        fin = t.get("assurance_fin")
        if not t.get("actif", True) or not fin:
            continue
        sortie = t.get("date_sortie")
        if sortie and (sortie <= jour.isoformat() or sortie <= fin):
            continue
        etape = etape_du_jour(fin, jour)
        if not etape:
            continue
        memoire = t.get("assurance_relance") or {}
        if memoire.get("fin") != fin:
            memoire = {"fin": fin}
        if memoire.get(etape):
            continue
        out.append((t, etape, memoire))
    return out


def adresse_utilisable(t):
    mail = (t.get("email") or "").strip().lower()
    return "@" in mail and mail not in ADRESSES_PROPRIETAIRE


def lire_locataires():
    """None tant que les colonnes ne sont pas creees dans la base."""
    r = requests.get(
        f"{L.SUPABASE_URL}/rest/v1/tenants",
        params={"select": "id,nom,logement,email,type_bail,actif,date_sortie,assurance_fin,assurance_relance",
                "actif": "eq.true", "order": "logement"},
        headers=L.SB, timeout=30,
    )
    if r.status_code == 400 and "assurance_" in r.text:
        return None
    r.raise_for_status()
    return r.json()


def memoriser(tenant_id, valeur):
    r = requests.patch(f"{L.SUPABASE_URL}/rest/v1/tenants", params={"id": f"eq.{tenant_id}"},
                       headers=L.SB_W, json={"assurance_relance": valeur}, timeout=30)
    r.raise_for_status()
    if len(r.json()) != 1:
        raise RuntimeError("fiche locataire non mise a jour")


def poster(cle, msg):
    """True seulement si Brevo accepte le message."""
    r = requests.post("https://api.brevo.com/v3/smtp/email",
                      headers={"api-key": cle, "Content-Type": "application/json"}, json=msg, timeout=30)
    if not r.ok:
        log(f"ERREUR : email refuse (HTTP {r.status_code}) : {r.text[:300]}")
        return False
    return True


def alerte_adresse(t, etape):
    expediteur = SAVADUR if est_savadur(t.get("logement")) else PERSO
    texte = (f"Le mail d'assurance ({etape}) pour {t.get('nom')} ({t.get('logement')}), échéance {fr(t['assurance_fin'])}, "
             "n'a pas été envoyé : l'adresse mail de la fiche locataire est absente ou est la vôtre. "
             "Corrigez la fiche : le mail partira au passage suivant.")
    return {"sender": expediteur, "to": [{"email": expediteur["email"]}],
            "subject": f"GMAO : mail d'assurance non envoyé à {t.get('nom')}",
            "htmlContent": f"<p>{html.escape(texte, quote=False)}</p>"}


def mail_essai(jour):
    """Exemple de preavis avec des donnees fictives, adresse a SAVADUR seulement."""
    exemple = {"nom": "J&A SAVADUR (essai)", "logement": "IMMEUBLE 26 RUE GENERAL DUBAIL — 3ème droite",
               "email": SAVADUR["email"], "type_bail": "habitation",
               "assurance_fin": (jour + timedelta(days=PREAVIS_JOURS)).isoformat()}
    m = message(exemple, "preavis")
    del m["bcc"]  # destinataire = expediteur : pas de copie en plus
    m["subject"] = "[ESSAI] " + m["subject"]
    return m


def envoyer_essai_demande(jour):
    """Si un essai est demande, l'envoie ; la demande reste tant que Brevo n'a pas accepte."""
    if not os.path.exists(DEMANDE_ESSAI):
        return True
    cle = sb_get_config("brevo_api_key")
    if not cle or not poster(cle, mail_essai(jour)):
        log("Essai non envoye : nouvel essai au prochain passage.")
        return False
    os.remove(DEMANDE_ESSAI)
    log(f"Mail d'essai envoye a {SAVADUR['email']}.")
    return True


def traiter(tenants, maintenant, essai=False):
    """Envoie ce qui est du. Renvoie le nombre d'echecs."""
    liste = a_faire(tenants, maintenant.date())
    log(f"{len(tenants)} locataire(s) en place, {sum(1 for t in tenants if t.get('assurance_fin'))} avec une echeance, "
        f"{len(liste)} mail(s) a envoyer.")
    if essai:
        for t, etape, _ in liste:
            if adresse_utilisable(t):
                m = message(t, etape)
                log(f"  [essai] {etape} -> {t['nom']} <{m['to'][0]['email']}> de {m['sender']['email']} : {m['subject']}")
            else:
                log(f"  [essai] {etape} -> {t['nom']} : adresse inutilisable, alerte au proprietaire")
        return 0
    if not liste:
        return 0
    if not HEURE_DEBUT <= maintenant.hour < HEURE_FIN:
        log(f"Hors des heures d'envoi ({HEURE_DEBUT}h-{HEURE_FIN}h) : report.")
        return 0
    cle = sb_get_config("brevo_api_key")
    if not cle:
        log("ERREUR : pas de cle Brevo, rien n'est envoye.")
        return 1
    echecs = 0
    for t, etape, memoire in liste:
        joignable = adresse_utilisable(t)
        marque = etape if joignable else f"alerte_{etape}"
        if memoire.get(marque):
            continue
        try:
            # note AVANT l'envoi : si l'ecriture echoue, rien ne part (jamais deux fois le meme mail)
            memoriser(t["id"], {**memoire, marque: maintenant.isoformat(timespec="seconds")})
            envoye = False
            try:
                envoye = poster(cle, message(t, etape) if joignable else alerte_adresse(t, etape))
            except requests.ConnectionError as e:
                log(f"ERREUR : Brevo injoignable ({type(e).__name__}).")
            if envoye:
                log(f"{etape if joignable else 'alerte adresse'} envoye(e) : {t['nom']} (echeance {fr(t['assurance_fin'])})")
            else:
                memoriser(t["id"], t.get("assurance_relance"))
                echecs += 1
        except Exception as e:  # un locataire en erreur n'empeche pas les autres
            log(f"ERREUR pour {t.get('nom')} : {type(e).__name__} : {str(e)[:200]}")
            echecs += 1
    return echecs


def main():
    essai = "--essai" in sys.argv
    maintenant = datetime.now()
    if "--date" in sys.argv:
        if not essai:
            log("--date ne s'utilise qu'avec --essai.")
            return 2
        maintenant = datetime.fromisoformat(sys.argv[sys.argv.index("--date") + 1] + "T10:00:00")
    essai_ok = essai or envoyer_essai_demande(maintenant.date())
    tenants = lire_locataires()
    if tenants is None:
        log("Colonnes d'assurance pas encore creees dans la base : rien a faire.")
        return 0 if essai_ok else 1
    return 1 if traiter(tenants, maintenant, essai) or not essai_ok else 0


if __name__ == "__main__":
    sys.exit(main())
