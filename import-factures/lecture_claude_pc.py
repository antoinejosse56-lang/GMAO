"""
Lecture des factures restees vides, par Claude Code sur le PC (tache planifiee "GMAO Lecture factures (Claude)").
Aucune cle API : c'est l'abonnement Claude d'Antoine qui lit les images, via l'outil de lecture de fichiers.

Ce script ne fait que preparer et enregistrer ; il ne supprime JAMAIS rien :

    python lecture_claude_pc.py liste
        Liste (JSON) les lignes `factures_a_valider` en attente dont un champ (entreprise, montant TTC, date) est
        vide et qui n'ont pas deja ete traitees ici, avec le fichier telecharge dans un dossier temporaire
        (photos reduites en JPEG). Maximum 10 par passage. Ignore les logos (< 20 Ko).

    python lecture_claude_pc.py enregistrer <id> [--entreprise X] [--date AAAA-MM-JJ] [--montant 123.45]
                                             [--description "Facture n° ... - objet"]
        Complete UNIQUEMENT les champs encore vides d'une ligne encore en attente (jamais d'ecrasement) et pose la
        note « Lecture Claude (PC) - verifier avant de valider ». Sans aucun champ (document illisible ou ce n'est
        pas une facture) : pose seulement la note correspondante, pour ne pas relire le meme fichier a chaque passage.
        --illisible        marque le fichier comme illisible
        --pas-une-facture  marque le fichier comme n'etant pas une facture
"""
import argparse
import io
import json
import os
import re
import sys
import tempfile
from datetime import date, timedelta

import requests
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
URL = os.environ["SUPABASE_URL"].rstrip("/")
KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
H = {"apikey": KEY, "Authorization": f"Bearer {KEY}"}
TABLE, BUCKET = "factures_a_valider", "factures-a-valider"
NOTE_OK = "Lecture Claude (PC) - verifier avant de valider."
NOTE_ILLISIBLE = "Lecture Claude (PC) : fichier illisible - saisie manuelle necessaire."
NOTE_PAS_FACTURE = "Lecture Claude (PC) : ce document ne ressemble pas a une facture - a verifier."
MAX_PAR_PASSAGE = 10


def liste():
    r = requests.get(f"{URL}/rest/v1/{TABLE}", headers=H, params={
        "select": "id,fichier_nom,storage_path,entreprise,montant_ttc,date_facture,description,erreur_extraction",
        "statut": "eq.en_attente",
        "storage_path": "not.is.null",
        "or": "(montant_ttc.is.null,entreprise.is.null,date_facture.is.null)",
        "order": "created_at.asc",
    }, timeout=30)
    r.raise_for_status()
    dossier = os.path.join(tempfile.gettempdir(), "gmao_lecture_claude")
    os.makedirs(dossier, exist_ok=True)
    out = []
    for x in r.json():
        if (x.get("erreur_extraction") or "").startswith("Lecture Claude"):
            continue
        ext = os.path.splitext(x["fichier_nom"])[1].lower()
        if ext not in (".pdf", ".jpg", ".jpeg", ".png"):
            continue
        sp = x["storage_path"]
        if sp.startswith(URL + "/storage/"):
            # photo prise dans l'appli (tuile « Facture photo ») ou saisie rapide : adresse complete, bucket documents-locataires
            f = requests.get(sp.split("?")[0], headers=H, timeout=60)
        else:
            f = requests.get(f"{URL}/storage/v1/object/{BUCKET}/{sp}", headers=H, timeout=60)
        if f.status_code != 200:
            continue
        contenu = f.content
        if ext != ".pdf":
            if len(contenu) < 20_000:  # logo de signature de mail
                continue
            try:
                from PIL import Image, ImageOps
                img = ImageOps.exif_transpose(Image.open(io.BytesIO(contenu))).convert("RGB")
                img.thumbnail((2000, 2000))
                buf = io.BytesIO()
                img.save(buf, "JPEG", quality=88)
                contenu, ext = buf.getvalue(), ".jpg"
            except Exception:
                pass
        chemin = os.path.join(dossier, x["id"] + ext)
        with open(chemin, "wb") as fh:
            fh.write(contenu)
        out.append({
            "id": x["id"], "fichier": x["fichier_nom"], "chemin_local": chemin,
            "deja_connu": {k: x.get(k) for k in ("entreprise", "montant_ttc", "date_facture", "description")},
        })
        if len(out) >= MAX_PAR_PASSAGE:
            break
    print(json.dumps(out, ensure_ascii=False, indent=2))


def enregistrer(a):
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", a.id):
        sys.exit("identifiant invalide")
    r = requests.get(f"{URL}/rest/v1/{TABLE}", headers=H, params={
        "select": "id,entreprise,montant_ttc,date_facture,description,statut", "id": f"eq.{a.id}"}, timeout=30)
    r.raise_for_status()
    rows = r.json()
    if not rows:
        sys.exit("ligne introuvable")
    ligne = rows[0]
    if ligne["statut"] != "en_attente":
        sys.exit(f"ligne deja traitee (statut {ligne['statut']}) : rien modifie")
    patch = {}
    if a.illisible:
        patch["erreur_extraction"] = NOTE_ILLISIBLE
    elif a.pas_une_facture:
        patch["erreur_extraction"] = NOTE_PAS_FACTURE
    else:
        if a.entreprise and not ligne.get("entreprise"):
            patch["entreprise"] = a.entreprise.strip()
        if a.date and ligne.get("date_facture") in (None, ""):
            d = date.fromisoformat(a.date)
            if d.year < 2000 or d > date.today() + timedelta(days=1):
                sys.exit("date invraisemblable : rien enregistre")
            patch["date_facture"] = d.isoformat()
        if a.montant is not None and ligne.get("montant_ttc") is None:
            if a.montant < 0:
                sys.exit("montant negatif : rien enregistre")
            patch["montant_ttc"] = round(a.montant, 2)
        if a.description and not ligne.get("description"):
            patch["description"] = a.description.strip()
        patch["erreur_extraction"] = NOTE_OK
    # filtre statut=en_attente : jamais de modification d'une ligne validee ou rejetee entre-temps
    p = requests.patch(f"{URL}/rest/v1/{TABLE}", headers={**H, "Content-Type": "application/json", "Prefer": "return=minimal"},
                       params={"id": f"eq.{a.id}", "statut": "eq.en_attente"}, json=patch, timeout=30)
    if p.status_code not in (200, 204):
        sys.exit(f"echec enregistrement ({p.status_code}) : {p.text[:200]}")
    print("enregistre :", ", ".join(k for k in patch if k != "erreur_extraction") or "(note seulement)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("liste")
    e = sub.add_parser("enregistrer")
    e.add_argument("id")
    e.add_argument("--entreprise")
    e.add_argument("--date")
    e.add_argument("--montant", type=float)
    e.add_argument("--description")
    e.add_argument("--illisible", action="store_true")
    e.add_argument("--pas-une-facture", action="store_true")
    args = ap.parse_args()
    liste() if args.cmd == "liste" else enregistrer(args)
