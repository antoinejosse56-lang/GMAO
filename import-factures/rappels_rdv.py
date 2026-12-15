"""
Rappels d'echeances qui demandent un RENDEZ-VOUS (controle technique d'un
vehicule, renouvellement de passeport / carte d'identite / permis...).

Regle : tant que le rendez-vous n'est pas pris - c'est-a-dire tant qu'aucune
date de RDV n'est saisie dans GMAO Pro - un rappel est envoye CHAQUE LUNDI a
10h sur l'agenda de Pauline et d'Antoine (agendas Google dedies
"GMAO - <nom>", comme sync_gamme_calendar.py). Il commence :
  - 1 mois avant la date limite du controle technique d'un vehicule ;
  - 6 mois avant l'expiration d'une piece d'identite (passeport, carte
    d'identite, carte de sejour), 1 mois avant pour un permis de conduire.
Une echeance deja depassee rappelle donc des maintenant.

Donnees lues dans Supabase :
  - assets.carte_grise.date_ct (date limite) / rdv_ct (RDV pris) ;
  - famille.documents[].date_expiry / rdv (RDV de renouvellement pris).
Le RDV est saisi dans GMAO Pro (fiche vehicule > Carte grise ; Famille >
Documents). Une fois la date de RDV saisie et a venir, le rappel disparait au
prochain passage horaire. Si le RDV est passe et que la date limite n'a pas
ete mise a jour, le rappel reprend (pour ne pas oublier de saisir la nouvelle
echeance).

Idempotent : chaque evenement porte une cle (extendedProperties.private) ;
le script cree les rappels manquants, met a jour les textes et supprime ceux
qui ne sont plus necessaires. Aucune table supplementaire.

Usage : python rappels_rdv.py [--simulation]   (lance toutes les heures par run_all.sh)
"""
import os
import sys
from datetime import date, datetime, timedelta

import requests

try:  # console Windows (cp1252) : ne jamais planter sur un emoji dans les journaux
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sync_gamme_calendar as gc  # noqa: E402  (OAuth Google, agendas dedies, destinataires)

SIMULATION = "--simulation" in sys.argv
TZ = "Europe/Paris"
PROP = "gmaoRappel"          # propriete privee commune a tous les rappels geres ici
CAL_API = "https://www.googleapis.com/calendar/v3/calendars"
IDENTITY_WORDS = ("passeport", "identité", "identite", "séjour", "sejour")
RENEWAL_WORDS = IDENTITY_WORDS + ("permis",)


def log(msg):
    print(f"[rappels-rdv] {msg}")


def parse(d):
    try:
        return datetime.strptime(str(d)[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def fr(d):
    return d.strftime("%d/%m/%Y")


def desired_reminders(today):
    """{cle: (titre, description)} des rappels actifs aujourd'hui."""
    out = {}
    for a in gc.fetch_all("assets", {"select": "id,name,category,carte_grise"}):
        cg = a.get("carte_grise") or {}
        limite = parse(cg.get("date_ct"))
        if not limite:
            continue
        rdv = parse(cg.get("rdv_ct"))
        if rdv and rdv >= today:
            continue
        if today < limite - timedelta(days=30):
            continue
        immat = f" ({cg['immat']})" if cg.get("immat") else ""
        etat = "dépassée" if limite < today else "échéance"
        titre = f"📅 Prendre RDV contrôle technique : {a['name']}{immat}"
        desc = (f"Contrôle technique de {a['name']}{immat} : date limite {fr(limite)} ({etat}).\n"
                + (f"Le RDV pris le {fr(rdv)} est passé : mettez à jour la nouvelle date limite.\n" if rdv else "")
                + "Dès que le RDV est pris, saisissez sa date dans GMAO Pro (fiche véhicule › Carte grise › « RDV contrôle technique pris le »).\n"
                "Rappel chaque lundi à 10h tant que le RDV n'est pas saisi.")
        out[f"ct:{a['id']}"] = (titre, desc)
    for f in gc.fetch_all("famille", {"select": "id,prenom,nom,documents"}):
        for d in f.get("documents") or []:
            typ = (d.get("type") or "")
            low = typ.lower()
            exp = parse(d.get("date_expiry"))
            if not exp or not any(w in low for w in RENEWAL_WORDS):
                continue
            rdv = parse(d.get("rdv"))
            if rdv and rdv >= today:
                continue
            lead = 183 if any(w in low for w in IDENTITY_WORDS) else 30
            if today < exp - timedelta(days=lead):
                continue
            etat = "expiré" if exp < today else "expire"
            titre = f"📅 Prendre RDV renouvellement {typ.lower()} : {f['prenom']}"
            desc = (f"{typ} de {f['prenom']} {f.get('nom') or ''} : {etat} le {fr(exp)}.\n"
                    + (f"Le RDV pris le {fr(rdv)} est passé : mettez à jour la nouvelle date d'expiration.\n" if rdv else "")
                    + "Dès que le RDV est pris, saisissez sa date dans GMAO Pro (Famille › Documents › « RDV de renouvellement pris le »).\n"
                    "Rappel chaque lundi à 10h tant que le RDV n'est pas saisi.")
            out[f"doc:{f['id']}:{d.get('id')}"] = (titre, desc.strip())
    return out


def next_monday_10(now):
    d = now.date()
    days = (7 - d.weekday()) % 7
    start = datetime(d.year, d.month, d.day, 10, 0) + timedelta(days=days)
    if start <= now:
        start += timedelta(days=7)
    return start


def event_body(key, titre, desc, start):
    end = start + timedelta(minutes=15)
    return {
        "summary": titre,
        "description": desc,
        "start": {"dateTime": start.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": TZ},
        "end": {"dateTime": end.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": TZ},
        "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=MO"],
        "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 0}]},
        "extendedProperties": {"private": {PROP: "1", "gmaoKey": key}},
    }


def list_managed(token, calendar_id):
    """Evenements-serie crees par ce script dans l'agenda : {cle: evenement}."""
    res, page = {}, None
    while True:
        params = {"privateExtendedProperty": f"{PROP}=1", "maxResults": 250, "singleEvents": "false"}
        if page:
            params["pageToken"] = page
        r = requests.get(f"{CAL_API}/{calendar_id}/events", headers=gc.gcal_headers(token), params=params, timeout=30)
        r.raise_for_status()
        j = r.json()
        for e in j.get("items", []):
            if e.get("status") == "cancelled":
                continue
            k = ((e.get("extendedProperties") or {}).get("private") or {}).get("gmaoKey")
            if k:
                res[k] = e
        page = j.get("nextPageToken")
        if not page:
            return res


def main():
    now = datetime.now()
    want = desired_reminders(now.date())
    log(f"{len(want)} rappel(s) actif(s) : {', '.join(sorted(want)) or 'aucun'}")
    token = gc.get_access_token()
    users = gc.fetch_all("users", {"select": "*"})
    targets = [u for u in users if (u.get("email") or "").lower() in gc.REMINDER_EMAILS]
    assets = {a["id"]: a for a in gc.fetch_all("assets", {"select": "id,category"})}
    tous = want
    for user in targets:
        cal = gc.ensure_user_calendar(token, user)
        if not cal:
            continue
        # controle technique : seulement pour les vehicules qui concernent cette personne
        want = {k: v for k, v in tous.items() if not k.startswith("ct:") or gc.concerne(user, assets.get(k[3:]))}
        have = list_managed(token, cal)
        for key, ev in have.items():
            if key not in want:
                if SIMULATION:
                    log(f"[simulation] {user['name']} : supprimerait {ev.get('summary')}")
                    continue
                gc.delete_event(token, cal, ev["id"])
                log(f"{user['name']} : rappel supprime ({ev.get('summary')})")
        for key, (titre, desc) in want.items():
            ev = have.get(key)
            if ev:
                if ev.get("summary") != titre or (ev.get("description") or "") != desc:
                    if SIMULATION:
                        log(f"[simulation] {user['name']} : mettrait a jour {titre}")
                        continue
                    r = requests.patch(f"{CAL_API}/{cal}/events/{ev['id']}", headers=gc.gcal_headers(token),
                                       json={"summary": titre, "description": desc}, timeout=30)
                    r.raise_for_status()
                    log(f"{user['name']} : rappel mis a jour ({titre})")
                continue
            if SIMULATION:
                log(f"[simulation] {user['name']} : creerait {titre}")
                continue
            r = requests.post(f"{CAL_API}/{cal}/events", headers=gc.gcal_headers(token),
                              json=event_body(key, titre, desc, next_monday_10(now)), timeout=30)
            r.raise_for_status()
            log(f"{user['name']} : rappel cree ({titre}), 1er passage lundi a 10h")
    log("Termine.")


if __name__ == "__main__":
    main()
