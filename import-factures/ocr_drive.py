"""
OCR GRATUIT via Google Drive, appele par import_factures.py (photos et PDF scannes sans cle API payante).

Principe : le fichier est envoye dans le Drive d'Antoine avec conversion en Google Doc (Google fait l'OCR en francais),
le texte est relu (export text/plain), puis le document temporaire est SUPPRIME aussitot (et la corbeille videe pour
ce fichier) - il ne reste rien dans le Drive. Portee OAuth drive.file : GMAO ne voit que ce qu'il cree lui-meme.
Le texte obtenu passe ensuite dans les memes heuristiques que les PDF a texte (montant, date, entreprise).

Inerte tant que GOOGLE_DRIVE_REFRESH_TOKEN (voir google_drive_auth.py), GOOGLE_CALENDAR_CLIENT_ID et
GOOGLE_CALENDAR_CLIENT_SECRET ne sont pas dans le .env. Ne leve jamais d'exception.

Test a la main (n'ecrit rien dans Supabase) :
    python ocr_drive.py "chemin/vers/facture.jpg"
"""
import io
import json
import os
import sys

import requests
from dotenv import load_dotenv

load_dotenv()

DRIVE = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
IMAGE_MAX_COTE = 2000
IMAGE_MIN_OCTETS = 20_000       # en dessous : logo de signature de mail
CONVERT_MAX_OCTETS = 1_900_000  # Google n'applique l'OCR qu'aux fichiers d'au plus ~2 Mo


def log(msg):
    print(f"[ocr-drive] {msg}")


def disponible():
    return all(os.environ.get(k, "").strip() for k in
               ("GOOGLE_DRIVE_REFRESH_TOKEN", "GOOGLE_CALENDAR_CLIENT_ID", "GOOGLE_CALENDAR_CLIENT_SECRET"))


def _access_token():
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": os.environ["GOOGLE_CALENDAR_CLIENT_ID"],
        "client_secret": os.environ["GOOGLE_CALENDAR_CLIENT_SECRET"],
        "refresh_token": os.environ["GOOGLE_DRIVE_REFRESH_TOKEN"],
        "grant_type": "refresh_token",
    }, timeout=30)
    r.raise_for_status()
    return r.json()["access_token"]


def _preparer(content, ext):
    """Renvoie (octets, mime) prets pour l'OCR, ou None. Photo : tournee (EXIF), reduite, JPEG sous ~1,9 Mo."""
    ext = ext.lower()
    if ext == ".pdf":
        return (content, "application/pdf") if len(content) <= CONVERT_MAX_OCTETS else None
    if ext not in (".jpg", ".jpeg", ".png"):
        return None
    if len(content) < IMAGE_MIN_OCTETS:
        log("image trop petite (logo ?), OCR ignore")
        return None
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return (content, "image/png" if ext == ".png" else "image/jpeg") if len(content) <= CONVERT_MAX_OCTETS else None
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(content))).convert("RGB")
        img.thumbnail((IMAGE_MAX_COTE, IMAGE_MAX_COTE))
        for q in (88, 75, 60):
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=q)
            if buf.tell() <= CONVERT_MAX_OCTETS:
                return buf.getvalue(), "image/jpeg"
        return None
    except Exception as e:
        log(f"image illisible : {type(e).__name__} {str(e)[:100]}")
        return None


def lire_texte(content, ext):
    """Texte reconnu par l'OCR de Google, ou None (inactif, fichier non adapte, erreur). Ne leve jamais."""
    if not disponible():
        return None
    prep = _preparer(content, ext)
    if not prep:
        return None
    data, mime = prep
    file_id = None
    try:
        h = {"Authorization": f"Bearer {_access_token()}"}
        boundary = "gmao_ocr_boundary"
        meta = json.dumps({"name": "gmao_ocr_temporaire", "mimeType": "application/vnd.google-apps.document"})
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{meta}\r\n"
            f"--{boundary}\r\nContent-Type: {mime}\r\n\r\n"
        ).encode("utf-8") + data + f"\r\n--{boundary}--".encode("utf-8")
        r = requests.post(
            UPLOAD, params={"uploadType": "multipart", "ocrLanguage": "fr", "fields": "id"},
            headers={**h, "Content-Type": f"multipart/related; boundary={boundary}"}, data=body, timeout=120,
        )
        if r.status_code != 200:
            log(f"conversion refusee ({r.status_code}) : {r.text[:300]}")
            return None
        file_id = r.json()["id"]
        t = requests.get(f"{DRIVE}/files/{file_id}/export", params={"mimeType": "text/plain"}, headers=h, timeout=60)
        if t.status_code != 200:
            log(f"export refuse ({t.status_code}) : {t.text[:200]}")
            return None
        texte = t.content.decode("utf-8", errors="replace").lstrip("﻿")
        log(f"texte lu ({len(texte)} caracteres)")
        return texte
    except Exception as e:
        log(f"echec OCR : {type(e).__name__} {str(e)[:160]}")
        return None
    finally:
        if file_id:  # le document temporaire ne doit jamais rester dans le Drive
            try:
                requests.delete(f"{DRIVE}/files/{file_id}", headers={"Authorization": f"Bearer {_access_token()}"}, timeout=30)
            except Exception as e:
                log(f"ATTENTION document temporaire {file_id} non supprime : {type(e).__name__} {str(e)[:100]}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("Usage : python ocr_drive.py fichier.(jpg|png|pdf)")
    if not disponible():
        sys.exit("Jeton Google Drive absent du .env : lancer google_drive_auth.py")
    with open(sys.argv[1], "rb") as f:
        contenu = f.read()
    print(lire_texte(contenu, os.path.splitext(sys.argv[1])[1]) or "(aucun texte)")
