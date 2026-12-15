"""
Google Tasks pour les BT de gamme (appele par sync_gamme_calendar.py, toutes les heures sur le NAS).

Chaque personne (Antoine, Pauline) a, dans SON compte Google, une liste "GMAO Pro" : un BT de gamme ouvert y
apparait comme une tache (echeance = jour du BT, ou aujourd'hui s'il est en retard - la tache est deplacee chaque jour).
Elle se coche dans l'appli Google Agenda / Google Tasks. Une tache cochee marque le BT "valide depuis l'agenda"
(work_orders.agenda_valide_at / agenda_valide_par) ; GMAO Pro termine alors le BT a son ouverture (meme logique que le
bouton "Terminer" : validerGamme, BT suivant), et les taches des autres personnes sont cochees a leur tour.

Jetons : GOOGLE_TASKS_REFRESH_TOKEN_ANTOINE / _PAULINE dans .env (voir google_tasks_auth.py). Une personne sans jeton
est simplement ignoree.
"""
import os
import re
from datetime import datetime

import requests

API = "https://tasks.googleapis.com/tasks/v1"
LIST_TITLE = "GMAO Pro"
MARK = "GMAO-BT:"
MARK_RE = re.compile(r"GMAO-BT:([0-9a-fA-F-]{36})")
# adresse du compte -> variable .env du jeton
TOKEN_KEYS = {
    "antoinejosse56@gmail.com": "GOOGLE_TASKS_REFRESH_TOKEN_ANTOINE",
    "pmuseux@gmail.com": "GOOGLE_TASKS_REFRESH_TOKEN_PAULINE",
}


def log(msg):
    print(f"[gamme-tasks] {msg}")


def _headers(h):
    return {"Authorization": f"Bearer {h['token']}", "Content-Type": "application/json"}


def _access_token(refresh):
    r = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": os.environ["GOOGLE_CALENDAR_CLIENT_ID"],
            "client_secret": os.environ["GOOGLE_CALENDAR_CLIENT_SECRET"],
            "refresh_token": refresh,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def _fetch_tasks(h):
    """{id du BT : tache} pour toutes les taches (cochees ou non) de la liste GMAO Pro."""
    out, page = {}, None
    while True:
        params = {"showCompleted": "true", "showHidden": "true", "maxResults": "100"}
        if page:
            params["pageToken"] = page
        r = requests.get(f"{API}/lists/{h['list_id']}/tasks", headers=_headers(h), params=params, timeout=30)
        r.raise_for_status()
        j = r.json()
        for t in j.get("items", []):
            m = MARK_RE.search(t.get("notes") or "")
            if m:
                out[m.group(1).lower()] = t
        page = j.get("nextPageToken")
        if not page:
            return out


def connect_all(users):
    """Une entree par destinataire ayant un jeton : {email, name, token, list_id, tasks}. Jamais d'exception."""
    handles = []
    for email, key in TOKEN_KEYS.items():
        refresh = os.environ.get(key)
        if not refresh:
            continue
        u = next((x for x in users if (x.get("email") or "").lower() == email), {})
        h = {"email": email, "name": u.get("name") or email}
        try:
            h["token"] = _access_token(refresh)
            lists = requests.get(f"{API}/users/@me/lists", headers=_headers(h), timeout=30)
            lists.raise_for_status()
            found = next((x for x in lists.json().get("items", []) if x.get("title") == LIST_TITLE), None)
            if not found:
                created = requests.post(f"{API}/users/@me/lists", headers=_headers(h), json={"title": LIST_TITLE}, timeout=30)
                created.raise_for_status()
                found = created.json()
                log(f"Liste \"{LIST_TITLE}\" creee pour {h['name']}")
            h["list_id"] = found["id"]
            h["tasks"] = _fetch_tasks(h)
        except Exception as e:  # une panne Tasks ne doit jamais bloquer la synchro agenda
            log(f"ATTENTION Google Tasks indisponible pour {email} : {type(e).__name__} {str(e)[:160]}")
            continue
        handles.append(h)
    return handles


def completed_by(handles, wo_id):
    """Nom de la premiere personne dont la tache de ce BT est cochee, sinon None."""
    for h in handles:
        t = h["tasks"].get(str(wo_id).lower())
        if t and t.get("status") == "completed":
            return h["name"]
    return None


def _task_body(wo, asset_name, today):
    due = (wo.get("due_date") or wo.get("date") or today.isoformat())[:10]
    due_date = datetime.strptime(due, "%Y-%m-%d").date()
    day = max(due_date, today)
    title = "🔧 " + wo["title"] + (f" (échéance {due_date.strftime('%d/%m')})" if due_date < today else "")
    lines = [wo.get("description") or ""]
    tr = wo.get("topo_ref") or {}
    location = " › ".join(tr[k] for k in ("propName", "zoneName", "subName") if tr.get(k))
    if location:
        lines.append(f"Localisation : {location}")
    if asset_name:
        lines.append(f"Équipement : {asset_name}")
    lines.append("Cochez cette tâche pour valider le BT dans GMAO Pro.")
    lines.append("")
    lines.append(MARK + str(wo["id"]))
    return {
        "title": title,
        "notes": "\n".join(l for l in lines if l is not None),
        "due": f"{day.isoformat()}T00:00:00.000Z",
    }


def sync_open(handles, wo, asset_name, today):
    """Cree ou deplace la tache de ce BT ouvert dans la liste de chaque personne."""
    body = _task_body(wo, asset_name, today)
    wid = str(wo["id"]).lower()
    for h in handles:
        t = h["tasks"].get(wid)
        try:
            if not t:
                r = requests.post(f"{API}/lists/{h['list_id']}/tasks", headers=_headers(h), json=body, timeout=30)
                r.raise_for_status()
                h["tasks"][wid] = r.json()
                log(f"Tache creee pour {h['name']} : {wo['title']}")
            elif t.get("status") != "completed" and (
                (t.get("due") or "")[:10] != body["due"][:10] or t.get("title") != body["title"]
            ):
                r = requests.patch(f"{API}/lists/{h['list_id']}/tasks/{t['id']}", headers=_headers(h), json=body, timeout=30)
                r.raise_for_status()
                h["tasks"][wid] = r.json()
                log(f"Tache deplacee pour {h['name']} : {wo['title']} -> {body['due'][:10]}")
        except Exception as e:
            log(f"ATTENTION tache non mise a jour ({h['name']}, {wo['title']}) : {type(e).__name__} {str(e)[:160]}")


def remove(handles, wo_id):
    """Supprime la tache de ce BT chez les personnes qu'il ne concerne pas. Ne surtout pas la cocher :
    une tache cochee validerait le BT."""
    wid = str(wo_id).lower()
    for h in handles:
        t = h["tasks"].get(wid)
        if not t:
            continue
        try:
            r = requests.delete(f"{API}/lists/{h['list_id']}/tasks/{t['id']}", headers=_headers(h), timeout=30)
            if r.status_code != 404:
                r.raise_for_status()
            del h["tasks"][wid]
            log(f"Tache retiree pour {h['name']} : {t.get('title', '')}")
        except Exception as e:
            log(f"ATTENTION tache non retiree ({h['name']}) : {type(e).__name__} {str(e)[:160]}")


def complete_tasks(handles, closed_ids, known_ids):
    """Coche les taches des BT termines / valides depuis l'agenda, et celles dont le BT n'existe plus."""
    closed = {str(i).lower() for i in closed_ids}
    known = {str(i).lower() for i in known_ids}
    for h in handles:
        for wid, t in list(h["tasks"].items()):
            if t.get("status") == "completed":
                continue
            if wid in closed or wid not in known:
                try:
                    r = requests.patch(
                        f"{API}/lists/{h['list_id']}/tasks/{t['id']}", headers=_headers(h),
                        json={"status": "completed"}, timeout=30,
                    )
                    r.raise_for_status()
                    h["tasks"][wid] = r.json()
                    log(f"Tache cochee pour {h['name']} : {t.get('title', '')}")
                except Exception as e:
                    log(f"ATTENTION tache non cochee ({h['name']}) : {type(e).__name__} {str(e)[:160]}")
