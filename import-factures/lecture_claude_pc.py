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
        --vehicule <id|plaque|nom>   rattache la facture a ce vehicule (asset_id, seulement si vide)
        --a-prevoir "Titre|Detail"   (repetable, exige --vehicule) ajoute un travail a prevoir, releve sur la facture,
                                     dans la fiche du vehicule (assets.a_prevoir). Ce n'est PAS un bon de travaux :
                                     aucun rappel, aucune tache, aucun compteur. Antoine le transforme en bon s'il veut.

    python lecture_claude_pc.py vehicules
        Liste (JSON) les vehicules connus (id, nom, immatriculation, marque, denomination) pour reconnaitre celui d'une facture.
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


def _norm(t):
    return re.sub(r"[^a-z0-9]", "", (t or "").lower())


def lire_vehicules():
    r = requests.get(f"{URL}/rest/v1/assets", headers=H, params={
        "select": "id,name,category,carte_grise,a_prevoir", "category": "in.(Véhicule,Bateau)"}, timeout=30)
    r.raise_for_status()
    return r.json()


def vehicules():
    out = []
    for v in lire_vehicules():
        cg = v.get("carte_grise") or {}
        out.append({"id": v["id"], "nom": v["name"], "immat": cg.get("immat"), "marque": cg.get("marque"),
                    "denomination": cg.get("denomination")})
    print(json.dumps(out, ensure_ascii=False, indent=2))


def trouver_vehicule(ref):
    ref = (ref or "").strip()
    liste_v = lire_vehicules()
    for v in liste_v:
        if v["id"] == ref:
            return v
    n = _norm(ref)
    if not n:
        return None
    trouves = [v for v in liste_v if n == _norm((v.get("carte_grise") or {}).get("immat")) or n == _norm(v["name"])]
    return trouves[0] if len(trouves) == 1 else None


def ajouter_a_prevoir(veh, facture_id, ligne, travaux):
    """Ajoute les travaux a prevoir dans assets.a_prevoir (sans doublon pour une meme facture et un meme titre)."""
    import uuid
    existants = veh.get("a_prevoir") or []
    deja = {(((x.get("source") or {}).get("facture_id")), _norm(x.get("titre"))) for x in existants}
    nouveaux = []
    for t in travaux:
        titre, _, detail = t.partition("|")
        titre, detail = titre.strip()[:120], detail.strip()[:600]
        if not titre or (facture_id, _norm(titre)) in deja:
            continue
        deja.add((facture_id, _norm(titre)))
        nouveaux.append({
            "id": uuid.uuid4().hex[:10], "titre": titre, "detail": detail,
            "source": {"facture_id": facture_id, "entreprise": ligne.get("entreprise"), "date": ligne.get("date_facture"),
                       "url": ligne.get("storage_path")},
            "ajoute_le": date.today().isoformat(),
        })
    if not nouveaux:
        return 0
    p = requests.patch(f"{URL}/rest/v1/assets", headers={**H, "Content-Type": "application/json", "Prefer": "return=minimal"},
                       params={"id": f"eq.{veh['id']}"}, json={"a_prevoir": existants + nouveaux}, timeout=30)
    if p.status_code not in (200, 204):
        sys.exit(f"echec ajout a prevoir ({p.status_code}) : {p.text[:200]}")
    return len(nouveaux)


def enregistrer(a):
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", a.id):
        sys.exit("identifiant invalide")
    r = requests.get(f"{URL}/rest/v1/{TABLE}", headers=H, params={
        "select": "id,entreprise,montant_ttc,date_facture,description,statut,asset_id,storage_path", "id": f"eq.{a.id}"}, timeout=30)
    r.raise_for_status()
    rows = r.json()
    if not rows:
        sys.exit("ligne introuvable")
    ligne = rows[0]
    if ligne["statut"] != "en_attente":
        sys.exit(f"ligne deja traitee (statut {ligne['statut']}) : rien modifie")
    patch = {}
    veh = None
    if a.vehicule:
        veh = trouver_vehicule(a.vehicule)
        if not veh:
            sys.exit("vehicule introuvable ou ambigu (utiliser la commande vehicules) : rien enregistre")
    if a.a_prevoir and not veh:
        sys.exit("--a-prevoir exige --vehicule : rien enregistre")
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
        if veh and not ligne.get("asset_id"):
            patch["asset_id"] = veh["id"]
    # filtre statut=en_attente : jamais de modification d'une ligne validee ou rejetee entre-temps
    p = requests.patch(f"{URL}/rest/v1/{TABLE}", headers={**H, "Content-Type": "application/json", "Prefer": "return=minimal"},
                       params={"id": f"eq.{a.id}", "statut": "eq.en_attente"}, json=patch, timeout=30)
    if p.status_code not in (200, 204):
        sys.exit(f"echec enregistrement ({p.status_code}) : {p.text[:200]}")
    print("enregistre :", ", ".join(k for k in patch if k != "erreur_extraction") or "(note seulement)")
    if veh and a.a_prevoir and not (a.illisible or a.pas_une_facture):
        ligne_maj = {**ligne, **patch}
        n = ajouter_a_prevoir(veh, ligne["id"], ligne_maj, a.a_prevoir)
        print(f"a prevoir ({veh['name']}) : {n} ajoute(s)")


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
    e.add_argument("--vehicule")
    e.add_argument("--a-prevoir", action="append")
    sub.add_parser("vehicules")
    args = ap.parse_args()
    {"liste": liste, "vehicules": vehicules}.get(args.cmd, lambda: enregistrer(args))()
