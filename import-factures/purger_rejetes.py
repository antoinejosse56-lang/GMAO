"""
Purge des documents REJETES dans la GMAO : un document rejete (factures,
devis ou documents a valider) ne doit etre conserve nulle part.

A chaque passage (horaire, via run_all.sh) :
  1. Supabase Storage : supprime le fichier (et l'apercu PDF) des lignes au
     statut 'rejete', puis vide storage_path / apercu_pdf_path de la ligne.
     La ligne elle-meme est conservee (chemin_relatif + content_hash servent
     a ne jamais reimporter ni reclasser le meme fichier).
     Un fichier encore reference ailleurs (une ligne non rejetee, un document
     d'un bien, d'un vehicule, d'une personne, un locataire...) n'est JAMAIS
     supprime.
  2. NAS : supprime du dossier surveille des documents (DOCUMENTS_WATCH_DIR)
     l'original d'un document rejete, a condition que son contenu soit
     strictement identique (SHA-256) a celui enregistre en base.
  (backup_to_nas.py ne copie deja jamais les lignes rejetees.)

Usage : python purger_rejetes.py [--simulation]
"""
import hashlib
import json
import os
import sys
from pathlib import Path
from urllib.parse import quote, unquote

import requests
from dotenv import load_dotenv

load_dotenv()

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
DOCUMENTS_WATCH_DIR = os.environ.get("DOCUMENTS_WATCH_DIR", "")
NAS_PERSO_PATH = os.environ.get("NAS_PERSO_PATH", "")
HEADERS = {"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}"}
SIMULATION = "--simulation" in sys.argv

# (table, bucket, colonnes de chemin Storage)
TABLES = [
    ("factures_a_valider", "factures-a-valider", ["storage_path"]),
    ("devis_a_valider", "devis-a-valider", ["storage_path"]),
    ("documents_a_valider", "documents-a-valider", ["storage_path", "apercu_pdf_path"]),
]


def log(msg):
    print(f"[purger-rejetes] {msg}")


def fetch(table, select, **params):
    rows, offset, page_size = [], 0, 1000
    while True:
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/{table}",
            params={"select": select, **params},
            headers={**HEADERS, "Range-Unit": "items", "Range": f"{offset}-{offset+page_size-1}"},
            timeout=60,
        )
        r.raise_for_status()
        page = r.json()
        rows += page
        if len(page) < page_size:
            return rows
        offset += page_size


def references_textuelles() -> str:
    """Tout ce qui peut contenir un lien vers un fichier du Storage.

    Toutes les colonnes de toutes les tables sont lues (liste demandee a l'API),
    pour qu'une nouvelle colonne de lien soit protegee sans modifier ce script.
    Au moindre echec de lecture on s'arrete : mieux vaut ne rien supprimer.
    """
    r = requests.get(f"{SUPABASE_URL}/rest/v1/", headers=HEADERS, timeout=60)
    r.raise_for_status()
    tables = list(r.json()["definitions"])
    if "factures" not in tables:
        raise RuntimeError("liste des tables incomplete, purge annulee")
    a_purger = {t for t, _, _ in TABLES}
    morceaux = []
    for table in tables:
        # les lignes rejetees ne protegent pas leur propre fichier
        filtre = {"or": "(statut.is.null,statut.neq.rejete)"} if table in a_purger else {}
        try:
            morceaux.append(json.dumps(fetch(table, "*", **filtre), ensure_ascii=False))
        except Exception as e:
            log(f"  lecture {table} impossible : {e}")
            raise
    blob = "\n".join(morceaux)
    # liens encodes (%20...) ou non : les deux formes doivent etre reconnues
    return blob + "\n" + unquote(blob)


def purger_storage():
    # 1. candidats : lignes rejetees qui ont encore un chemin Storage
    candidats = {}  # (table, bucket) -> [ligne]
    total = 0
    for table, bucket, cols in TABLES:
        sel = "id,statut," + ",".join(cols)
        filtre = "(" + ",".join(f"{c}.not.is.null" for c in cols) + ")"
        rows = fetch(table, sel, statut="eq.rejete", **{"or": filtre})
        if rows:
            candidats[(table, bucket, tuple(cols))] = rows
            total += len(rows)
    if not total:
        log("Storage : aucun fichier rejete a supprimer.")
        return
    log(f"Storage : {total} ligne(s) rejetee(s) avec fichier a examiner.")

    # 2. chemins proteges : utilises par une ligne non rejetee ou references par un lien
    proteges = set()
    for table, bucket, cols in TABLES:
        for r in fetch(table, "statut," + ",".join(cols)):
            if r["statut"] == "rejete":
                continue
            for c in cols:
                if r.get(c):
                    proteges.add(f"{bucket}/{r[c]}")
    blob = references_textuelles()

    supprimes = gardes = 0
    for (table, bucket, cols), rows in candidats.items():
        a_supprimer = {}  # chemin -> True
        lignes_ok = []    # lignes dont tous les fichiers sont supprimables
        for r in rows:
            chemins = [r[c] for c in cols if r.get(c)]
            # une reference textuelle vise un fichier d'un bucket precis (/<bucket>/<chemin> dans l'URL)
            if any(f"{bucket}/{p}" in proteges or f"/{bucket}/{p}" in blob or f"/{bucket}/{quote(p)}" in blob for p in chemins):
                gardes += 1
                log(f"  GARDE (encore reference) : {table} {r['id'][:8]} {chemins[0]}")
                continue
            lignes_ok.append(r)
            for p in chemins:
                a_supprimer[p] = True
        chemins = list(a_supprimer)
        if SIMULATION:
            log(f"  [simulation] {table} : {len(chemins)} fichier(s) a supprimer, {len(lignes_ok)} ligne(s) a nettoyer")
            continue
        for i in range(0, len(chemins), 50):
            lot = chemins[i:i + 50]
            r = requests.delete(f"{SUPABASE_URL}/storage/v1/object/{bucket}", headers={**HEADERS, "Content-Type": "application/json"},
                                json={"prefixes": lot}, timeout=120)
            if r.status_code != 200:
                log(f"  ERREUR suppression Storage {bucket} : {r.status_code} {r.text[:200]}")
                lignes_ok = [x for x in lignes_ok if not any(x.get(c) in lot for c in cols)]
            else:
                supprimes += len(lot)
        # 3. la ligne ne pointe plus vers un fichier
        ids = [x["id"] for x in lignes_ok]
        for i in range(0, len(ids), 100):
            lot = ids[i:i + 100]
            r = requests.patch(f"{SUPABASE_URL}/rest/v1/{table}", params={"id": "in.(" + ",".join(lot) + ")"},
                               headers={**HEADERS, "Content-Type": "application/json", "Prefer": "return=minimal"},
                               json={c: None for c in cols}, timeout=60)
            if r.status_code not in (200, 204):
                log(f"  ATTENTION : {table} lignes non nettoyees ({r.status_code} {r.text[:150]})")
    log(f"Storage : {supprimes} fichier(s) supprime(s), {gardes} garde(s) car encore references.")


def purger_nas():
    if not DOCUMENTS_WATCH_DIR:
        return
    watch = Path(DOCUMENTS_WATCH_DIR)
    if not watch.is_dir():
        log(f"NAS : dossier introuvable {DOCUMENTS_WATCH_DIR}")
        return
    rejetes = {r["chemin_relatif"]: r for r in fetch("documents_a_valider", "chemin_relatif,content_hash", statut="eq.rejete") if r.get("content_hash")}
    n = 0
    for p in sorted(watch.iterdir()):
        info = rejetes.get(p.name) if p.is_file() else None
        if not info:
            continue
        try:
            h = hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError as e:
            log(f"  NAS : lecture impossible {p.name} : {e}")
            continue
        if h != info["content_hash"]:
            log(f"  NAS : GARDE {p.name} (contenu different de celui rejete)")
            continue
        if SIMULATION:
            log(f"  [simulation] NAS : supprimerait {p.name}")
            continue
        try:
            p.unlink()
            n += 1
            log(f"  NAS : supprime {p.name}")
        except OSError as e:
            log(f"  NAS : suppression impossible {p.name} : {e}")
    log(f"NAS : {n} original(aux) rejete(s) supprime(s).")


def main():
    if not SUPABASE_URL or not SERVICE_KEY:
        sys.exit("SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY manquants dans .env")
    purger_storage()
    purger_nas()


if __name__ == "__main__":
    main()
