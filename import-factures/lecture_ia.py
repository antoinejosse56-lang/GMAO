"""
Lecture automatique d'une facture / d'un ticket par Claude (vision), appelee par import_factures.py.

Pour une PHOTO (.jpg/.jpeg/.png), un PDF SCANNE (sans texte exploitable) ou un PDF dont les heuristiques n'ont pas
trouve le montant, le fichier est envoye a l'API Anthropic qui renvoie : fournisseur, date, numero, HT/TVA/TTC, objet.
Les champs trouves pre-remplissent la ligne `factures_a_valider` (a verifier puis valider dans GMAO Pro comme avant).

Inerte tant que ANTHROPIC_API_KEY n'est pas dans le .env : aucune erreur, le comportement reste celui d'avant.
Appel HTTP direct (requests, comme tous les autres scripts) : le Python 3.9 du NAS ne peut pas installer le SDK `anthropic`.

Reglages optionnels (.env) :
    ANTHROPIC_API_KEY      cle API (https://console.anthropic.com) - obligatoire pour activer la lecture
    ANTHROPIC_MODEL        modele (defaut claude-opus-5-5)
    IA_MAX_PAR_PASSAGE     nombre maximum de fichiers lus par passage (defaut 30, garde-fou de cout)

Test a la main (n'ecrit rien dans Supabase) :
    python lecture_ia.py "chemin/vers/facture.jpg"
"""
import base64
import io
import json
import os
import sys
from datetime import date, timedelta

import requests
from dotenv import load_dotenv

load_dotenv()

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"
DEFAULT_MODEL = "claude-opus-5-5"
IMAGE_MAX_COTE = 2000          # px : assez pour lire un ticket, bien en dessous de la limite de l'API
IMAGE_MIN_OCTETS = 20_000      # en dessous : logo / pastille de signature de mail, pas une facture
PDF_MAX_OCTETS = 20_000_000    # limite de requete 32 Mo apres base64

_lues = 0  # fichiers deja lus pendant ce passage


def log(msg):
    print(f"[lecture-ia] {msg}")


def disponible():
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


def _max_par_passage():
    try:
        return int(os.environ.get("IA_MAX_PAR_PASSAGE", "30"))
    except ValueError:
        return 30


def _nullable(t):
    return {"anyOf": [{"type": t}, {"type": "null"}]}


SCHEMA = {
    "type": "object",
    "properties": {
        "est_une_facture": {"type": "boolean"},
        "fournisseur": _nullable("string"),
        "date_facture": _nullable("string"),
        "numero_facture": _nullable("string"),
        "objet": _nullable("string"),
        "montant_ht": _nullable("number"),
        "montant_tva": _nullable("number"),
        "montant_ttc": _nullable("number"),
    },
    "required": ["est_une_facture", "fournisseur", "date_facture", "numero_facture", "objet",
                 "montant_ht", "montant_tva", "montant_ttc"],
    "additionalProperties": False,
}

SYSTEM = (
    "Tu aides a la comptabilite d'une SCI francaise (location immobiliere). On te remet la photo ou le scan "
    "d'une facture, d'un ticket de caisse ou d'un recu ; tu en extrais les champs demandes.\n"
    "Regles :\n"
    "- fournisseur = l'entreprise qui EMET le document (jamais le client : SCI J&A SAVADUR, Josse, Museux...). "
    "Nom commercial tel qu'imprime, sans forme juridique inutile.\n"
    "- date_facture = date d'emission du document, au format AAAA-MM-JJ (pas la date d'echeance ni de livraison).\n"
    "- numero_facture = numero du document tel qu'imprime, sinon null.\n"
    "- objet = 3 a 8 mots decrivant l'achat (ex : « Achat outillage », « Remplacement chaudiere »), sans numero ni prix.\n"
    "- montants en euros, nombres decimaux avec un point, sans symbole. montant_ttc = total TTC a payer de la "
    "facture (pas un acompte, pas un reste a payer partiel). Sans TVA distincte (ticket, micro-entrepreneur), "
    "mets le total payé dans montant_ttc et null pour la TVA.\n"
    "- Une valeur illisible ou absente = null. N'invente jamais, ne devine pas un chiffre flou.\n"
    "- est_une_facture = false si le document n'est pas une facture / ticket / recu (autre photo, courrier, devis)."
)


def _image_base64(content):
    """Photo -> (media_type, base64) : tournee selon l'EXIF, reduite a IMAGE_MAX_COTE px, JPEG. None si illisible."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        if len(content) > 4_500_000:
            return None
        return "image/jpeg", base64.standard_b64encode(content).decode("ascii")
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(content)))
        img = img.convert("RGB")
        img.thumbnail((IMAGE_MAX_COTE, IMAGE_MAX_COTE))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=88)
        return "image/jpeg", base64.standard_b64encode(buf.getvalue()).decode("ascii")
    except Exception as e:
        log(f"image illisible : {type(e).__name__} {str(e)[:100]}")
        return None


def _bloc_fichier(content, ext):
    ext = ext.lower()
    if ext == ".pdf":
        if len(content) > PDF_MAX_OCTETS:
            log("PDF trop volumineux, lecture IA ignoree")
            return None
        return {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                               "data": base64.standard_b64encode(content).decode("ascii")}}
    if ext in (".jpg", ".jpeg", ".png"):
        if len(content) < IMAGE_MIN_OCTETS:
            log("image trop petite (logo ?), lecture IA ignoree")
            return None
        img = _image_base64(content)
        if not img:
            return None
        return {"type": "image", "source": {"type": "base64", "media_type": img[0], "data": img[1]}}
    return None


def _date_valide(s):
    try:
        d = date.fromisoformat((s or "")[:10])
    except ValueError:
        return None
    if d.year < 2000 or d > date.today() + timedelta(days=1):
        return None
    return d.isoformat()


def _montant(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return round(float(v), 2) if v >= 0 else None


def lire_facture(content, ext):
    """Renvoie {entreprise, date_facture, montant_ttc, description, note} ou None (cle absente, plafond atteint,
    fichier non lisible, erreur reseau/API, refus). Ne leve jamais d'exception."""
    global _lues
    if not disponible():
        return None
    if _lues >= _max_par_passage():
        log(f"plafond de {_max_par_passage()} lectures par passage atteint, le reste sera lu au prochain passage... "
            "ou a la main")
        return None
    bloc = _bloc_fichier(content, ext)
    if not bloc:
        return None
    _lues += 1
    body = {
        "model": os.environ.get("ANTHROPIC_MODEL", "").strip() or DEFAULT_MODEL,
        "max_tokens": 4000,
        "system": SYSTEM,
        "output_config": {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
        "messages": [{"role": "user", "content": [bloc, {"type": "text", "text": "Extrais les champs de ce document."}]}],
    }
    try:
        r = requests.post(
            API_URL,
            headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"].strip(), "anthropic-version": API_VERSION,
                     "content-type": "application/json"},
            json=body, timeout=180,
        )
        if r.status_code != 200:
            log(f"API {r.status_code} : {r.text[:300]}")
            return None
        msg = r.json()
        if msg.get("stop_reason") in ("refusal", "max_tokens"):
            log(f"reponse inutilisable (stop_reason={msg.get('stop_reason')})")
            return None
        texte = next((b.get("text", "") for b in msg.get("content", []) if b.get("type") == "text"), "")
        data = json.loads(texte)
    except Exception as e:
        log(f"echec lecture IA : {type(e).__name__} {str(e)[:160]}")
        return None

    usage = msg.get("usage") or {}
    log(f"lu ({usage.get('input_tokens', '?')} tokens entrants, {usage.get('output_tokens', '?')} sortants)")
    if not data.get("est_une_facture"):
        return {"entreprise": None, "date_facture": None, "montant_ttc": None, "description": None,
                "note": "Lecture automatique : ce document ne ressemble pas a une facture ou un ticket - a verifier."}

    ht, tva, ttc = _montant(data.get("montant_ht")), _montant(data.get("montant_tva")), _montant(data.get("montant_ttc"))
    fournisseur = (data.get("fournisseur") or "").strip() or None
    numero = (data.get("numero_facture") or "").strip()
    objet = (data.get("objet") or "").strip()
    description = " - ".join(x for x in ((f"Facture n° {numero}" if numero else ""), objet) if x) or None

    alertes = []
    if ttc is None:
        alertes.append("montant TTC non lu")
    elif ht is not None and tva is not None and abs(ht + tva - ttc) > 0.02:
        alertes.append(f"HT {ht:.2f} + TVA {tva:.2f} different du TTC {ttc:.2f}")
    note = "Pre-rempli par lecture automatique (IA) - verifier avant de valider"
    if alertes:
        note += " (" + " ; ".join(alertes) + ")"
    return {
        "entreprise": fournisseur,
        "date_facture": _date_valide(data.get("date_facture")),
        "montant_ttc": ttc,
        "description": description,
        "note": note + ".",
    }


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("Usage : python lecture_ia.py fichier.(jpg|png|pdf)")
    if not disponible():
        sys.exit("ANTHROPIC_API_KEY absente du .env : lecture IA inactive.")
    chemin = sys.argv[1]
    with open(chemin, "rb") as f:
        contenu = f.read()
    res = lire_facture(contenu, os.path.splitext(chemin)[1])
    print(json.dumps(res, ensure_ascii=False, indent=2))
