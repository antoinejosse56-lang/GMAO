"""
Sauvegarde tous les fichiers des 3 buckets Supabase Storage (documents-
locataires, factures-a-valider, devis-a-valider) vers le NAS, repartis dans
2 partages reseau distincts selon qu'un fichier concerne SAVADUR/Dubail ou
tout le reste (perso) - Supabase reste le stockage principal/en ligne de
l'application, ce script ne fait qu'une copie de sauvegarde en plus.

Idempotent : un fichier dont une copie IDENTIQUE (empreinte MD5) est deja a
destination n'est pas retelecharge. Si un AUTRE fichier occupe deja ce nom,
la copie est faite a cote avec un suffixe : rien n'est ecrase ni ignore. Les
noms trop longs sont raccourcis. TOUS les espaces de stockage sont copies.

Verification : chaque fichier est controle (copie existante ou relue apres
ecriture, comparee a l'empreinte de l'original). Code de sortie 2 si un seul
fichier manque. `--simulation` : controle seulement, n'ecrit rien.

Restauration : <partage Perso>/_Sauvegarde base GMAO/manifeste_fichiers.json dit, pour chaque fichier, son espace
et son chemin d'origine, son empreinte et ou se trouve sa copie sur le NAS. Une entree n'est jamais retiree.

Pour une facture, c'est le choix fait dans le GMAO (table factures : compte, bien, fournisseur) qui decide de
sa place : <SAVADUR ou PERSO>/<bien>/<local>/Factures/<fournisseur>/. Si ce choix change, la copie est DEPLACEE.
Sans bien : <partage>/Factures non classées/. Les fichiers techniques ou pas encore classes vont tous dans
<partage Perso>/_Application/, jamais cote SAVADUR. Les copies de documents rejetes partent a la corbeille du NAS.

La repartition SAVADUR/Dubail vs Perso est deduite des memes regles que
l'application (champ `compte` quand il existe, sinon nom du bien/logement
contenant "dubail"). Chaque fichier rattachable a un bien/locataire/equipement
est range et renomme lisiblement (voir nas_naming.py) plutot que mirrore tel
quel :
  - documents-locataires/identite/<tenant_id>/...   -> <bien>/Locataires/ (tenant.logement)
  - documents-locataires/assurance/<tenant_id>/...  -> <bien>/Locataires/
  - documents-locataires/edl/<edl_id>/...           -> <bien>/Documents/
  - documents-locataires/bt/<wo_id>/...             -> <bien ou Vehicules>/Travaux/
  - documents-locataires/vehicules/<asset_id>/...   -> Vehicules/<nom>/Documents/
  - documents-locataires/factures/<owner_id>/...    -> <bien ou Vehicules>/Factures/ (drive_url matche)
  - documents-locataires/biens/<slug>/...           -> <bien>/Documents/
  - factures-a-valider/<...> (statut='valide')      -> <bien ou Vehicules>/Factures/
  - devis-a-valider/<...> (statut='valide')         -> <bien ou Vehicules>/Devis/
Une ligne source introuvable (fichier orphelin, jamais rattache a rien cote
appli) part en mirroir brut sous <root>/<bucket>/<chemin d'origine>, cote
Perso par defaut si le bien/l'equipement n'est pas determinable non plus.

Usage :
    pip install -r requirements.txt
    copier .env.example en .env et remplir les valeurs NAS_* (voir commentaire)
    python backup_to_nas.py
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import requests
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from requests.exceptions import HTTPError
from requests.utils import quote
from urllib3.util.retry import Retry
from urllib.parse import unquote

from nas_naming import sanitize_filename, year_month, dest_folder, dest_filename, dest_facture, equipment_name_for, is_savadur_for, dubail_filter

load_dotenv()

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
NAS_SAVADUR_PATH = os.environ.get("NAS_SAVADUR_PATH", "")
NAS_PERSO_PATH = os.environ.get("NAS_PERSO_PATH", "")
NAS_USER = os.environ.get("NAS_USER", "")
NAS_PASSWORD = os.environ.get("NAS_PASSWORD", "")

HEADERS = {"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}"}
# Espaces connus ; la liste reelle est demandee a Supabase a chaque passage, pour qu'un nouvel espace ne soit
# jamais oublie.
BUCKETS = ["documents-locataires", "factures-a-valider", "devis-a-valider", "documents-a-valider"]
SIMULATION = "--simulation" in sys.argv
MAX_NOM = 180       # octets par nom de fichier/dossier (limite du NAS : 255)
META = {}           # (bucket, chemin) -> taille / empreinte annoncees par le stockage
LISTES = {}         # dossier -> noms presents (evite de relister le meme dossier des milliers de fois)
MANIFESTE = {}      # "bucket/chemin" -> ou se trouve la copie verifiee
NOM_MANIFESTE = ("_Sauvegarde base GMAO", "manifeste_fichiers.json")
TECHNIQUE = "_Application"          # fichiers de l'application et documents pas encore classes
MIROIRS = ("devis-a-valider", "documents-a-valider", "documents-locataires", "factures-a-valider", TECHNIQUE)
IMAGES = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")
PETITE_IMAGE = 200_000              # octets : en dessous, une image recue par mail est une signature / un logo
GARDES = set()                      # copies en place a ce passage : jamais retirees
VIDES = set()                       # dossiers ou un fichier a ete retire : supprimes s'ils sont vides

# Execution non surveillee (tache planifiee) : les blips reseau passagers (DNS,
# Wi-Fi, NAS qui repond avec un temps de retard) ne doivent jamais faire
# planter tout le script - seule une vraie panne durable doit remonter en
# erreur. Retries automatiques sur toute requete HTTP (Supabase), + reprise
# manuelle sur l'ecriture NAS (voir write_with_retry).
SESSION = requests.Session()
_retry = Retry(total=5, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504])
SESSION.mount("https://", HTTPAdapter(max_retries=_retry))
SESSION.mount("http://", HTTPAdapter(max_retries=_retry))
requests = SESSION  # tous les appels requests.get/post ci-dessous passent par la session avec retries


def log(msg):
    print(f"[backup-nas] {msg}")


def bien_document_dest(root, doc, tenants=None):
    """'<root>/<bien>/Documents/<annee>.<mois>.<notes ou type><ext>' pour une
    ligne bien_documents (DPE, amiante, etc.) - `notes` est en general plus
    precis que `type` (ex: "DPE" / "Etat Parasitaire") quand il est renseigne.
    Un document rattache a un locataire (tenant_id) va dans <bien>/Locataires/
    avec le nom du locataire a la fin : '<annee>.<mois>.<libelle>.<Locataire><ext>'."""
    bien = doc.get("bien")
    notes, genre = doc.get("notes") or "", doc.get("type") or ""
    # un type deja descriptif (courriers importes) fait un meilleur nom qu'une longue note
    label = (genre if len(notes) > 80 and len(genre) >= 30 else notes or genre) or "Document"
    parsed = parse_storage_url(doc.get("document_url") or "")
    ext = Path(parsed[1]).suffix if parsed else ".pdf"
    tenant = (tenants or {}).get(doc.get("tenant_id")) if doc.get("tenant_id") else None
    if tenant:
        nom = sanitize_filename(tenant.get("nom")) if tenant.get("nom") else "Locataire"
        name = ".".join([year_month(doc.get("date")), sanitize_filename(label), nom]) + ext
        return dest_folder(root, "Locataires", bien=bien) / name
    name = ".".join([year_month(doc.get("date")), sanitize_filename(label)]) + ext
    return dest_folder(root, "Documents", bien=bien) / name


def edl_dest(root, edl, tenants):
    """'<root>/<bien>/Documents/<annee>.<mois>.EDL <Entree|Sortie>.<Locataire><ext>'."""
    bien = edl.get("bien")
    parsed = parse_storage_url(edl.get("pdf_url") or "")
    ext = Path(parsed[1]).suffix if parsed else ".pdf"
    type_label = "Entree" if edl.get("type") == "entree" else "Sortie"
    tenant = tenants.get(edl.get("tenant_id")) or {}
    name = ".".join([
        year_month(edl.get("date")),
        f"EDL {type_label}",
        sanitize_filename(tenant.get("nom")) if tenant.get("nom") else "Locataire",
    ]) + ext
    return dest_folder(root, "Documents", bien=bien) / name


def documents_locataires_dest(path, cls):
    """Tente de ranger un fichier de documents-locataires (identite,
    assurance, bt, vehicules, factures - voir prefixes en tete de fichier)
    dans l'arborescence <bien>/<categorie>/... comme les factures/devis/
    documents deja traites. Renvoie (root, dest) si resolu, sinon
    (None, None) : l'appelant retombe alors sur le mirroir brut du bucket."""
    parts = path.split("/")
    if len(parts) < 2:
        return None, None
    kind, ident = parts[0], parts[1]
    ext = Path(path).suffix

    locataire = cls["tenants"].get(kind if len(parts) == 2 else ident) or {}
    if (locataire.get("nom") or "").strip().upper() == "TEST":
        return None, None

    # <tenant_id>/bail.pdf et autres pieces posees directement dans le dossier du locataire
    if len(parts) == 2 and kind in cls["tenants"]:
        tenant = cls["tenants"][kind]
        bien = tenant.get("logement")
        root = NAS_SAVADUR_PATH if is_savadur_for(bien) else NAS_PERSO_PATH
        nom = sanitize_filename(tenant.get("nom")) if tenant.get("nom") else "Locataire"
        libelle = sanitize_filename(Path(path).stem.replace("_", " ").capitalize())
        return root, dest_folder(root, "Locataires", bien=bien) / f"{libelle}.{nom}{ext}"

    # photos d'etat des lieux
    if kind == "edl" and ident in cls["edls"]:
        e = cls["edls"][ident]
        bien = e.get("bien")
        root = NAS_SAVADUR_PATH if dubail_filter(bien) else NAS_PERSO_PATH
        dossier = f"EDL photos {year_month(e.get('date'))}"
        return root, dest_folder(root, "Documents", bien=bien) / dossier / sanitize_filename(parts[-1])

    if kind in ("identite", "assurance"):
        tenant = cls["tenants"].get(ident)
        if not tenant:
            return None, None
        bien = tenant.get("logement")
        root = NAS_SAVADUR_PATH if is_savadur_for(bien) else NAS_PERSO_PATH
        nom = sanitize_filename(tenant.get("nom")) if tenant.get("nom") else "Locataire"
        if kind == "identite":
            photo = next((p for p in (tenant.get("identite_photos") or []) if p.get("path") == path), None)
            date_str = photo.get("date") if photo else None
            label = sanitize_filename(photo.get("label")) if photo and photo.get("label") else "Pièce identité"
        else:
            date_str = None
            label = "Assurance habitation"
        name = ".".join([year_month(date_str), label, nom]) + ext
        return root, dest_folder(root, "Locataires", bien=bien) / name

    if kind == "vehicules":
        asset = cls["assets"].get(ident)
        if not asset:
            return None, None
        root = NAS_SAVADUR_PATH if is_savadur_for(None, ident, cls["assets"]) else NAS_PERSO_PATH
        name = ".".join([year_month(None), "Photo véhicule"]) + ext
        return root, dest_folder(root, "Documents", equipment=asset.get("name")) / name

    if kind == "bt":
        wo = cls["work_orders"].get(ident)
        if not wo:
            return None, None
        bien = None
        equipment = None
        asset = cls["assets"].get(wo.get("asset_id")) if wo.get("asset_id") else None
        if asset:
            if asset.get("category") == "Véhicule":
                equipment = asset.get("name")
            else:
                bien = asset.get("name")
        if not bien and not equipment:
            topo = wo.get("topo_ref") or {}
            if topo.get("propName"):
                bien = " - ".join(x for x in [topo.get("propName"), topo.get("zoneName"), topo.get("subName")] if x)
        root = NAS_SAVADUR_PATH if is_savadur_for(bien, wo.get("asset_id"), cls["assets"]) else NAS_PERSO_PATH
        label = sanitize_filename(wo.get("title")) if wo.get("title") else "Bon de travaux"
        name = ".".join([year_month(wo.get("date")), label]) + ext
        return root, dest_folder(root, "Travaux", bien=bien, equipment=equipment) / name

    if kind == "factures":
        f = cls["factures_by_owner"].get(ident)
        if not f:
            return None, None
        bien = f.get("bien")
        equipment = None if bien else equipment_name_for(f.get("asset_id"), None, cls["assets"])
        is_savadur = (f["compte"] == "savadur") if f.get("compte") else is_savadur_for(bien, f.get("asset_id"), cls["assets"])
        root = NAS_SAVADUR_PATH if is_savadur else NAS_PERSO_PATH
        dest = dest_facture(root, ext, f.get("date"), f.get("fournisseur"), f.get("description"),
                            bien=bien, equipment=equipment)
        return root, dest

    return None, None


def connect_nas_share(unc_path):
    """Authentifie la session Windows sur le partage reseau (net use) - sans
    ca, un chemin \\\\serveur\\partage protege par mot de passe n'est pas
    accessible en lecture/ecriture depuis Python. Tolere le cas "deja
    connecte" (relance du script)."""
    if os.name != "nt" or not unc_path:  # Windows seulement : sur le NAS (Linux) les partages sont des dossiers locaux
        return
    result = subprocess.run(
        ["net", "use", unc_path, NAS_PASSWORD, f"/user:{NAS_USER}"],
        capture_output=True, text=True,
    )
    combined = (result.stdout + result.stderr).lower()
    if result.returncode != 0 and "déjà" not in combined and "already" not in combined and "multiple" not in combined:
        log(f"  ATTENTION connexion NAS ({unc_path}) : {result.stdout.strip()} {result.stderr.strip()}")


def fetch_all(table, select):
    """Pagine {table}?select={select} par lots de 1000 (meme convention que
    import_factures.py - PostgREST plafonne chaque requete a 1000 lignes)."""
    rows = []
    offset = 0
    page_size = 1000
    while True:
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/{table}",
            params={"select": select},
            headers={**HEADERS, "Range-Unit": "items", "Range": f"{offset}-{offset + page_size - 1}"},
            timeout=30,
        )
        resp.raise_for_status()
        page = resp.json()
        rows.extend(page)
        if len(page) < page_size:
            break
        offset += page_size
    return rows


def parse_storage_url(url):
    """Extrait (bucket, path) d'une URL publique Supabase Storage, ou None si
    l'URL ne correspond pas au format attendu (.../object/public/<bucket>/<path>?...)."""
    marker = "/object/public/"
    idx = (url or "").find(marker)
    if idx == -1:
        return None
    rest = url[idx + len(marker):].split("?", 1)[0]
    bucket, _, path = rest.partition("/")
    return (bucket, path) if bucket and path else None


def factures_par_fichier():
    """"<bucket>/<chemin>" -> lignes de la table factures qui utilisent ce fichier."""
    factures = fetch_all("factures", "id,bien,asset_id,famille_id,fournisseur,date,description,compte,drive_url,document_url")
    liens = {}

    def lier(cle, f):
        for c in {cle, unquote(cle)}:
            if f not in liens.setdefault(c, []):
                liens[c].append(f)

    for f in factures:
        for champ in ("document_url", "drive_url"):
            parsed = parse_storage_url(f.get(champ) or "")
            if parsed:
                lier("/".join(parsed), f)
    par_id = {f["id"]: f for f in factures}
    for r in fetch_all("factures_a_valider", "storage_path,apercu_pdf_path,statut,facture_id"):
        f = par_id.get(r.get("facture_id"))
        if f and r.get("statut") == "valide":
            for c in ("storage_path", "apercu_pdf_path"):
                if r.get(c):
                    lier(f"factures-a-valider/{r[c]}", f)
    return liens


def empreintes_rejetees():
    """SHA-256 des documents rejetes dans le GMAO et presents nulle part ailleurs avec un autre statut."""
    rejetees, gardees = set(), set()
    for table in ("factures_a_valider", "devis_a_valider", "documents_a_valider"):
        for r in fetch_all(table, "content_hash,statut"):
            if r.get("content_hash"):
                (rejetees if r.get("statut") == "rejete" else gardees).add(r["content_hash"])
    return rejetees - gardees


def build_classification():
    """Precharge les tables necessaires pour deduire SAVADUR/Dubail (True) ou
    Perso (False/inconnu) a partir d'un id ou d'un fragment de chemin, et pour
    renommer lisiblement les documents/EDL deja rattaches a un bien (au lieu
    du nom brut horodate issu de l'upload)."""
    tenants = {t["id"]: t for t in fetch_all("tenants", "id,logement,nom,identite_photos")}
    assets = {a["id"]: a for a in fetch_all("assets", "id,name,compte,category")}
    work_orders = {w["id"]: w for w in fetch_all("work_orders", "id,asset_id,topo_ref,title,date")}
    edls = {e["id"]: e for e in fetch_all("logement_edl", "id,bien,tenant_id,type,date,pdf_url")}
    factures = [f for f in fetch_all("factures", "drive_url,compte") if f.get("drive_url")]
    factures_av = {f["storage_path"]: f for f in fetch_all("factures_a_valider", "storage_path,bien,statut,entreprise,description,date_facture,asset_id") if f.get("storage_path")}
    devis_av = {d["storage_path"]: d for d in fetch_all("devis_a_valider", "storage_path,bien,statut,entreprise,motif,date_devis,wo_id") if d.get("storage_path")}
    documents_av = {}
    famille = {f["id"]: f for f in fetch_all("famille", "id,prenom,nom")}
    for d in fetch_all("documents_a_valider", "storage_path,apercu_pdf_path,bien,statut,fichier_nom,type,date_document,famille_id,asset_id"):
        for k in ("storage_path", "apercu_pdf_path"):
            if d.get(k):
                documents_av[d[k]] = d

    # Cle "<owner_id>" -> ligne factures, pour ranger une photo prise depuis
    # l'appli (documents-locataires/factures/<owner_id>/...) comme une facture
    # normale (bien/asset_id/date/fournisseur/description) plutot que le
    # mirroir brut.
    factures_by_owner = {}
    for f in fetch_all("factures", "bien,asset_id,fournisseur,date,description,compte,drive_url"):
        parsed = parse_storage_url(f.get("drive_url") or "")
        if parsed and parsed[0] == "documents-locataires":
            segs = parsed[1].split("/")
            if len(segs) >= 2 and segs[0] == "factures":
                factures_by_owner[segs[1]] = f

    # Cle "<bucket>/<path>" -> ligne, pour renommer un document/EDL quel que
    # soit le bucket physique ou il a fini par atterrir (certains anciens
    # bien_documents pointent encore vers factures-a-valider, herites du
    # pipeline mail avant leur reclassement manuel en diagnostic).
    bien_docs_by_key = {}
    try:
        bien_docs = fetch_all("bien_documents", "bien,type,date,notes,document_url,tenant_id")
    except HTTPError:  # colonne tenant_id pas encore creee (add_documents_locataire.sql)
        bien_docs = fetch_all("bien_documents", "bien,type,date,notes,document_url")
    for d in bien_docs:
        parsed = parse_storage_url(d.get("document_url") or "")
        if parsed:
            bien_docs_by_key["/".join(parsed)] = d
    edl_by_key = {}
    for e in edls.values():
        parsed = parse_storage_url(e.get("pdf_url") or "")
        if parsed:
            edl_by_key["/".join(parsed)] = e

    def tenant_is_savadur(tenant_id):
        t = tenants.get(tenant_id)
        return dubail_filter(t.get("logement")) if t else None

    def asset_is_savadur(asset_id):
        a = assets.get(asset_id)
        if not a:
            return None
        if a.get("compte"):
            return a["compte"] == "savadur"
        return dubail_filter(a.get("name"))

    def wo_is_savadur(wo_id):
        w = work_orders.get(wo_id)
        if not w:
            return None
        if w.get("asset_id"):
            r = asset_is_savadur(w["asset_id"])
            if r is not None:
                return r
        return dubail_filter((w.get("topo_ref") or {}).get("propName"))

    def edl_is_savadur(edl_id):
        e = edls.get(edl_id)
        return dubail_filter(e.get("bien")) if e else None

    def facture_photo_is_savadur(owner_id):
        for f in factures:
            if owner_id in f["drive_url"]:
                return f.get("compte") == "savadur"
        return None

    return {
        "tenant": tenant_is_savadur,
        "asset": asset_is_savadur,
        "wo": wo_is_savadur,
        "edl": edl_is_savadur,
        "facture_photo": facture_photo_is_savadur,
        "factures_av": factures_av,
        "devis_av": devis_av,
        "documents_av": documents_av,
        "famille": famille,
        "bien_docs_by_key": bien_docs_by_key,
        "edl_by_key": edl_by_key,
        "tenants": tenants,
        "assets": assets,
        "work_orders": work_orders,
        "factures_by_owner": factures_by_owner,
        "factures_par_cle": factures_par_fichier(),
        "edls": edls,
    }


def classify_documents_locataires(path, cls):
    """True = SAVADUR/Dubail, False = Perso (par defaut si non determinable)."""
    parts = path.split("/")
    if len(parts) < 2:
        return False
    kind, ident = parts[0], parts[1]
    if kind in ("identite", "assurance"):
        result = cls["tenant"](ident)
    elif kind == "edl":
        result = cls["edl"](ident)
    elif kind == "bt":
        result = cls["wo"](ident)
    elif kind == "vehicules":
        result = cls["asset"](ident)
    elif kind == "factures":
        result = cls["facture_photo"](ident)
    elif kind == "biens":
        result = dubail_filter(ident)
    else:
        result = None
    return bool(result)


def list_all_objects(bucket, prefix=""):
    """Liste recursivement tous les fichiers d'un bucket : l'API Supabase Storage
    ne liste qu'un niveau a la fois, un "dossier" apparait comme une entree sans
    id/metadata et doit etre explore separement."""
    objects = []
    offset = 0
    limit = 100
    while True:
        resp = requests.post(
            f"{SUPABASE_URL}/storage/v1/object/list/{bucket}",
            headers={**HEADERS, "Content-Type": "application/json"},
            json={"prefix": prefix, "limit": limit, "offset": offset, "sortBy": {"column": "name", "order": "asc"}},
            timeout=30,
        )
        resp.raise_for_status()
        page = resp.json()
        for item in page:
            full_path = f"{prefix}{item['name']}" if not prefix or prefix.endswith("/") else f"{prefix}/{item['name']}"
            if item.get("id") is None and item.get("metadata") is None:
                objects.extend(list_all_objects(bucket, full_path + "/"))
            elif item["name"] != ".emptyFolderPlaceholder":
                objects.append(full_path)
                META[(bucket, full_path)] = item.get("metadata") or {}
        if len(page) < limit:
            break
        offset += limit
    return objects


def download_object(bucket, path):
    resp = requests.get(f"{SUPABASE_URL}/storage/v1/object/{bucket}/{quote(path)}", headers=HEADERS, timeout=180)
    resp.raise_for_status()
    return resp.content


def write_with_retry(dest: Path, content: bytes, root: str, attempts=3):
    """Ecrit sur le NAS avec quelques tentatives : une coupure Wi-Fi/SMB
    passagere ne doit pas faire echouer definitivement un fichier alors que le
    reste du lot se deroule normalement. Retente une reconnexion (net use)
    entre chaque tentative, au cas ou la session NAS ait ete coupee."""
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
            return
        except OSError as e:
            last_error = e
            if attempt < attempts:
                connect_nas_share(root)
                time.sleep(3)
    raise last_error


def destination(bucket, path, cls):
    """(racine, chemin lisible) ou ranger ce fichier sur le NAS."""
    row = None
    if bucket == "documents-locataires":
        is_savadur = classify_documents_locataires(path, cls)
    elif bucket == "factures-a-valider":
        row = cls["factures_av"].get(path)
        is_savadur = dubail_filter(row.get("bien")) if row else False
    elif bucket == "devis-a-valider":
        row = cls["devis_av"].get(path)
        is_savadur = dubail_filter(row.get("bien")) if row else False
    else:  # documents-a-valider et tout autre espace
        row = cls["documents_av"].get(path) if bucket == "documents-a-valider" else None
        is_savadur = dubail_filter(row.get("bien")) if row else False

    # Document (diagnostic, EDL...) deja rattache a un bien dans le GMAO :
    # verifie en priorite, quel que soit le bucket physique - certains
    # bien_documents anciens pointent encore vers factures-a-valider
    # (heritage du pipeline mail avant leur reclassement manuel).
    key = f"{bucket}/{path}"
    bien_doc = cls["bien_docs_by_key"].get(key)
    edl_row = cls["edl_by_key"].get(key)
    if not edl_row and not bien_doc and row and row.get("statut") == "rejete":
        # Rejete dans le GMAO (carte de visite, image de mail, doublon...) : pas
        # de copie sur le NAS. Une copie deja faite avant le rejet n'est jamais
        # supprimee par ce script.
        return None, None
    if edl_row:
        is_savadur = dubail_filter(edl_row.get("bien"))
        root = NAS_SAVADUR_PATH if is_savadur else NAS_PERSO_PATH
        dest = edl_dest(root, edl_row, cls["tenants"])
    elif bien_doc:
        is_savadur = dubail_filter(bien_doc.get("bien"))
        root = NAS_SAVADUR_PATH if is_savadur else NAS_PERSO_PATH
        dest = bien_document_dest(root, bien_doc, cls["tenants"])
    elif row and row.get("statut") == "valide" and bucket == "documents-a-valider" and not row.get("bien") and (row.get("famille_id") or row.get("asset_id")):
        # Document classe sur une personne (Perso/Famille/<nom>/Documents) ou un
        # vehicule/bateau (<Vehicules>/<nom>/Documents) - meme rangement et meme
        # nom que import_documents.py (<annee>.<mois>.<type>.<nom d'origine>).
        stem = Path(row.get("fichier_nom") or path).stem
        nom_fichier = dest_filename(Path(path).suffix, row.get("date_document"), row.get("type"), stem, fallback="Document")
        if row.get("famille_id"):
            m = cls["famille"].get(row["famille_id"]) or {}
            nom_complet = f"{m.get('prenom') or ''} {m.get('nom') or ''}".strip() or "Sans nom"
            root = NAS_PERSO_PATH
            dest = dest_folder(root, "Documents", equipment=nom_complet, equipment_kind="Famille") / nom_fichier
            if (row.get("type") or "").startswith("Facture Ville de Lorient"):
                # Factures scolaires/creche : Famille/<enfant>/Factures Ville de Lorient/<annee>/
                an = (row.get("date_document") or "")[:4] or "Sans date"
                dest = dest.parent.parent / "Factures Ville de Lorient" / an / nom_fichier
        else:
            asset = cls["assets"].get(row["asset_id"]) or {}
            root = NAS_SAVADUR_PATH if cls["asset"](row["asset_id"]) else NAS_PERSO_PATH
            dest = dest_folder(root, "Documents", equipment=asset.get("name") or "Sans nom") / nom_fichier
    elif row and row.get("statut") == "valide" and bucket in ("factures-a-valider", "devis-a-valider"):
        # Facture/devis deja validee dans le GMAO : rangee et renommee
        # lisiblement (<bien>/<Factures|Devis>/<annee.mois.Entreprise.
        # Description>.ext, ou <Vehicules>/<nom> a defaut de bien pour
        # une depense liee a un vehicule/bateau) au lieu du mirroir brut
        # du bucket - une fois validee, le nom d'origine issu du mail n'a
        # plus d'interet et la noyer avec les centaines d'autres fichiers
        # "a valider" la rendait introuvable.
        kind = "Factures" if bucket == "factures-a-valider" else "Devis"
        date_str = row.get("date_facture") if bucket == "factures-a-valider" else row.get("date_devis")
        description = row.get("description") if bucket == "factures-a-valider" else row.get("motif")
        bien = row.get("bien")
        equipment = None if bien else equipment_name_for(
            row.get("asset_id"), row.get("wo_id"), cls["assets"], cls["work_orders"]
        )
        if not bien and equipment:
            asset_id_for_savadur = row.get("asset_id") or (cls["work_orders"].get(row.get("wo_id")) or {}).get("asset_id")
            is_savadur = bool(cls["asset"](asset_id_for_savadur)) if asset_id_for_savadur else False
        root = NAS_SAVADUR_PATH if is_savadur else NAS_PERSO_PATH
        if kind == "Factures":
            dest = dest_facture(root, Path(path).suffix, date_str, row.get("entreprise"), description,
                                bien=bien, equipment=equipment)
        else:
            dest = dest_folder(root, kind, bien=bien, equipment=equipment) / dest_filename(
                Path(path).suffix, date_str, row.get("entreprise"), description
            )
    else:
        # Autres documents-locataires deja rattaches a un bien/locataire/
        # equipement dans le GMAO (identite, assurance, bt, vehicules,
        # factures-photo) : mem principe que ci-dessus. Repli sur le
        # mirroir brut si la ligne source est introuvable (fichier
        # orphelin - jamais rattache a rien cote appli).
        root_resolved, resolved_dest = (
            documents_locataires_dest(path, cls) if bucket == "documents-locataires" else (None, None)
        )
        if resolved_dest:
            root, dest = root_resolved, resolved_dest
        else:
            root = NAS_PERSO_PATH
            dest = Path(root) / TECHNIQUE / bucket / Path(path)
    return root, dest


def dest_depuis_facture(f, ext, cls):
    """Place d'une facture selon le choix fait dans le GMAO."""
    bien = (f.get("bien") or "").strip() or None
    equipment = None if bien else equipment_name_for(f.get("asset_id"), None, cls["assets"])
    if f.get("compte"):
        savadur = f["compte"] == "savadur"
    else:
        savadur = is_savadur_for(bien, f.get("asset_id"), cls["assets"])
    root = NAS_SAVADUR_PATH if savadur else NAS_PERSO_PATH
    membre = cls["famille"].get(f.get("famille_id")) if not bien and not equipment else None
    if membre:
        nom = f"{membre.get('prenom') or ''} {membre.get('nom') or ''}".strip() or "Sans nom"
        dossier = dest_folder(root, "Factures", equipment=nom, equipment_kind="Famille")
        return root, dossier / dest_filename(ext, f.get("date"), f.get("fournisseur"), f.get("description"))
    return root, dest_facture(root, ext, f.get("date"), f.get("fournisseur"), f.get("description"),
                              bien=bien, equipment=equipment)


def destinations(bucket, path, cls):
    """Toutes les places ou ce fichier doit se trouver : [(racine, chemin)]. Liste vide = pas de copie."""
    cle = f"{bucket}/{path}"
    factures = cls["factures_par_cle"].get(cle)
    # les factures scolaires d'un enfant gardent leur rangement propre (documents-a-valider)
    if factures and not (bucket == "documents-a-valider" and all(f.get("famille_id") and not f.get("bien") for f in factures)):
        places = {}
        for f in factures:
            root, dest = dest_depuis_facture(f, Path(path).suffix, cls)
            places.setdefault(str(dest.parent).lower(), (root, dest))   # un exemplaire par dossier
        return list(places.values())
    if (bucket.endswith("-a-valider") and Path(path).suffix.lower() in IMAGES
            and (META.get((bucket, path), {}).get("size") or PETITE_IMAGE) < PETITE_IMAGE
            and cle not in cls["bien_docs_by_key"] and cle not in cls["edl_by_key"]):
        row = cls["factures_av" if bucket == "factures-a-valider" else "devis_av" if bucket == "devis-a-valider" else "documents_av"].get(path)
        if not row or row.get("statut") != "valide":
            return []                                                   # signature / logo de mail
    root, dest = destination(bucket, path, cls)
    return [(root, dest)] if root else []


def chemin_court(dest, root, cle):
    """Raccourcit les noms trop longs pour le NAS, en gardant une marque unique."""
    morceaux = []
    for nom in dest.relative_to(root).parts:
        if len(nom.encode("utf-8")) > MAX_NOM:
            ext = Path(nom).suffix if len(Path(nom).suffix) <= 10 else ""
            tige = nom[: len(nom) - len(ext)] if ext else nom
            marque = " ~" + hashlib.md5(cle.encode("utf-8")).hexdigest()[:8]
            while len((tige + marque + ext).encode("utf-8")) > MAX_NOM:
                tige = tige[:-1]
            nom = tige.rstrip(". ") + marque + ext
        morceaux.append(nom)
    court = Path(root).joinpath(*morceaux)
    antislash = chr(92)
    if os.name == "nt" and len(str(court)) > 240 and str(court).startswith(antislash * 2):
        prefixe = antislash * 2 + "?" + antislash
        if not str(court).startswith(prefixe):
            court = Path(prefixe + "UNC" + antislash + str(court)[2:])
    return court


def empreinte(fichier):
    h = hashlib.md5()
    with open(fichier, "rb") as f:
        for bloc in iter(lambda: f.read(1 << 20), b""):
            h.update(bloc)
    return h.hexdigest()


def attendu(bucket, path):
    """(taille, empreinte MD5 ou None) annoncees par le stockage pour l'original."""
    meta = META.get((bucket, path), {})
    etag = (meta.get("eTag") or "").strip(chr(34))
    return meta.get("size"), etag if re.fullmatch("[0-9a-f]{32}", etag) else None


def noms_du_dossier(dossier):
    if dossier not in LISTES:
        LISTES[dossier] = set(os.listdir(dossier)) if os.path.isdir(dossier) else set()
    return LISTES[dossier]


def deja_copie(dest, taille, md5):
    """Fichier identique deja present sous ce nom ou une de ses variantes ("nom (2)", "nom (marque)")."""
    for nom in sorted(noms_du_dossier(dest.parent), key=lambda n: n != dest.name):
        if not (nom.lower().startswith(dest.stem.lower()) and Path(nom).suffix.lower() == dest.suffix.lower()):
            continue
        f = dest.parent / nom
        if not f.is_file() or (taille is not None and f.stat().st_size != taille):
            continue
        if md5 is not None:
            if empreinte(f) == md5:
                return f
        elif taille is not None and nom == dest.name:
            return f
    return None


def emplacement_libre(dest, cle):
    """`dest` s'il est libre, sinon une variante : un fichier existant n'est jamais ecrase."""
    pris = {n.lower() for n in noms_du_dossier(dest.parent)}
    if dest.name.lower() not in pris:
        return dest
    marque = hashlib.md5(cle.encode("utf-8")).hexdigest()[:6]
    n = 1
    while True:
        nom = f"{dest.stem} ({marque}{'' if n == 1 else ' ' + str(n)}){dest.suffix}"
        if nom.lower() not in pris:
            return dest.parent / nom
        n += 1


def meme_chemin(p):
    s = str(p)
    long_unc = chr(92) * 2 + "?" + chr(92) + "UNC" + chr(92)
    if s.startswith(long_unc):
        s = chr(92) * 2 + s[len(long_unc):]
    return os.path.normcase(os.path.normpath(s))


def mettre_a_la_corbeille(fichier):
    """Jamais de suppression definitive : le fichier va dans la corbeille du partage (#recycle)."""
    fichier = Path(fichier)
    VIDES.add(fichier.parent)
    if os.name == "nt":
        os.remove(fichier)                     # par le reseau, le NAS le place lui-meme dans #recycle
    else:
        racine = next(Path(r) for r in (NAS_SAVADUR_PATH, NAS_PERSO_PATH) if str(fichier).startswith(str(Path(r)) + os.sep))
        cible = racine / "#recycle" / fichier.relative_to(racine)
        cible.parent.mkdir(parents=True, exist_ok=True)
        if cible.exists():
            cible = cible.with_name(f"{cible.stem} ({int(time.time())}){cible.suffix}")
        os.replace(fichier, cible)
    LISTES.pop(fichier.parent, None)


def deplacer(source, cible):
    source = Path(source)
    cible.parent.mkdir(parents=True, exist_ok=True)
    if cible.exists():
        raise ValueError(f"deplacement annule : {cible} existe deja")
    try:
        os.replace(source, cible)
    except OSError:                            # d'un partage a l'autre : copie verifiee puis retrait
        contenu = source.read_bytes()
        cible.write_bytes(contenu)
        if empreinte(cible) != hashlib.md5(contenu).hexdigest():
            raise ValueError("copie differente de l'original")
        mettre_a_la_corbeille(source)
    VIDES.add(source.parent)
    LISTES.pop(source.parent, None)


def lire_manifeste():
    """"bucket/chemin" -> chemin de la copie faite au passage precedent."""
    fichier = os.path.join(NAS_PERSO_PATH, *NOM_MANIFESTE)
    if not os.path.exists(fichier):
        return {}
    with open(fichier, encoding="utf-8") as f:
        entrees = json.load(f)["fichiers"]
    racines = {"savadur": NAS_SAVADUR_PATH, "perso": NAS_PERSO_PATH}
    return {cle: Path(racines[e["partage"]]) / Path(e["chemin_nas"]) for cle, e in entrees.items()}


def retirer_rejetes(anciens, presents):
    """Met a la corbeille les copies de documents rejetes dans le GMAO."""
    rejetes = empreintes_rejetees()
    candidats = {p for cle, p in anciens.items() if cle not in presents}
    for racine in (NAS_SAVADUR_PATH, NAS_PERSO_PATH):
        for miroir in MIROIRS:
            for dossier, _, noms in os.walk(os.path.join(racine, miroir)):
                candidats.update(Path(dossier) / n for n in noms)
    retires = 0
    for p in sorted(candidats, key=str):
        try:
            if not p.is_file() or meme_chemin(p) in GARDES or hashlib.sha256(p.read_bytes()).hexdigest() not in rejetes:
                continue
            log(f"  {'[simulation] ' if SIMULATION else ''}REJETE, a la corbeille : {p}")
            if not SIMULATION:
                mettre_a_la_corbeille(p)
            retires += 1
        except OSError as e:
            log(f"  ERREUR retrait {p} : {e}")
    log(f"Copies de documents rejetes retirees : {retires}.")


def supprimer_dossiers_vides():
    racines = {meme_chemin(NAS_SAVADUR_PATH), meme_chemin(NAS_PERSO_PATH)}
    for dossier in sorted(VIDES, key=lambda d: -len(str(d))):
        while meme_chemin(dossier) not in racines:
            try:
                os.rmdir(dossier)              # echoue si le dossier n'est pas vide : voulu
            except OSError:
                break
            dossier = dossier.parent


def noter_manifeste(cle, fichier, taille, md5):
    """Retient ou se trouve la copie verifiee d'un fichier (pour pouvoir le remettre a sa place)."""
    antislash = chr(92)
    chemin = str(fichier)
    long_unc = antislash * 2 + "?" + antislash + "UNC" + antislash
    if chemin.startswith(long_unc):
        chemin = antislash * 2 + chemin[len(long_unc):]
    for partage, racine in (("savadur", NAS_SAVADUR_PATH), ("perso", NAS_PERSO_PATH)):
        if chemin.startswith(str(Path(racine))):
            relatif = chemin[len(str(Path(racine))):].replace(antislash, "/").lstrip("/")
            MANIFESTE[cle] = {"partage": partage, "chemin_nas": relatif,
                              "taille": taille if taille is not None else fichier.stat().st_size,
                              "md5": md5 or empreinte(fichier)}
            return
    raise ValueError(f"copie hors des partages NAS : {chemin}")


def ecrire_manifeste():
    """Fusionne avec la liste precedente : un fichier disparu de l'application garde son entree."""
    fichier = os.path.join(NAS_PERSO_PATH, *NOM_MANIFESTE)
    ancien = {}
    if os.path.exists(fichier):
        with open(fichier, encoding="utf-8") as f:
            ancien = json.load(f)["fichiers"]
    ancien.update(MANIFESTE)
    os.makedirs(os.path.dirname(fichier), exist_ok=True)
    with open(fichier + ".part", "w", encoding="utf-8") as f:
        json.dump({"date": time.strftime("%Y-%m-%d %H:%M:%S"), "fichiers": ancien}, f, ensure_ascii=False, indent=1)
    os.replace(fichier + ".part", fichier)
    log(f"Manifeste de restauration : {len(ancien)} fichier(s), dont {len(MANIFESTE)} confirme(s) ce passage.")


def backup_bucket(bucket, cls, paths, anciens):
    """Met chaque fichier d'un espace a sa place et le verifie. Renvoie (verifies, copies, manquants)."""
    log(f"  {len(paths)} fichier(s) dans {bucket}.")
    verifies = copies = ignores = deplaces = 0
    manquants = []
    for path in paths:
        cle = f"{bucket}/{path}"
        try:
            places = destinations(bucket, path, cls)
            if not places:
                ignores += 1
                continue
            taille, md5 = attendu(bucket, path)
            ancien = anciens.get(cle)
            en_place = []
            for root, dest in places:
                dest = chemin_court(dest, root, cle)
                present = deja_copie(dest, taille, md5)
                # la copie d'avant n'est plus a sa place (choix change dans le GMAO) : on la deplace
                deplacable = (not present and ancien is not None and md5 is not None and ancien.is_file()
                              and meme_chemin(ancien) not in GARDES and empreinte(ancien) == md5)
                if present:
                    GARDES.add(meme_chemin(present))
                    en_place.append((present, taille, md5))
                elif SIMULATION:
                    if deplacable:
                        GARDES.add(meme_chemin(ancien))
                        log(f"  [simulation] DEPLACE {ancien} -> {dest}")
                        deplaces += 1
                        en_place.append((ancien, taille, md5))
                    else:
                        log(f"  [simulation] COPIE {cle} -> {dest}")
                        copies += 1
                elif deplacable:
                    cible = emplacement_libre(dest, cle)
                    deplacer(ancien, cible)
                    noms_du_dossier(cible.parent).add(cible.name)
                    log(f"  DEPLACE {ancien} -> {cible}")
                    GARDES.add(meme_chemin(cible))
                    en_place.append((cible, taille, md5))
                    deplaces += 1
                else:
                    contenu = download_object(bucket, path)
                    original = md5 or hashlib.md5(contenu).hexdigest()
                    if hashlib.md5(contenu).hexdigest() != original or (taille is not None and len(contenu) != taille):
                        raise ValueError("le telechargement differe de l'original")
                    cible = emplacement_libre(dest, cle)
                    write_with_retry(cible, contenu, root)
                    if empreinte(cible) != original:
                        raise ValueError("le fichier relu sur le NAS differe de l'original")
                    noms_du_dossier(cible.parent).add(cible.name)
                    GARDES.add(meme_chemin(cible))
                    en_place.append((cible, len(contenu), original))
                    copies += 1
            if en_place:
                noter_manifeste(cle, *en_place[0])
                verifies += 1
                # ancienne copie restee ailleurs alors que la bonne est en place
                if (ancien is not None and md5 is not None and ancien.is_file()
                        and meme_chemin(ancien) not in GARDES and empreinte(ancien) == md5):
                    log(f"  {'[simulation] ' if SIMULATION else ''}ANCIENNE COPIE, a la corbeille : {ancien}")
                    if not SIMULATION:
                        mettre_a_la_corbeille(ancien)
            elif SIMULATION:
                manquants.append(cle)
        except Exception as e:
            manquants.append(cle)
            log(f"  ERREUR {cle} : {e}")
    log(f"  {bucket} : {verifies}/{len(paths)} verifie(s) a l'identique, dont {copies} copie(s) et {deplaces} deplacement(s), "
        f"{len(manquants)} manquant(s), {ignores} rejete(s) ou signature(s) volontairement non copie(s).")
    return verifies, copies, manquants


def main():
    if not SUPABASE_URL or not SERVICE_KEY:
        sys.exit("SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY manquants dans .env")
    if not NAS_SAVADUR_PATH or not NAS_PERSO_PATH:
        sys.exit("NAS_SAVADUR_PATH / NAS_PERSO_PATH manquants dans .env")

    connect_nas_share(NAS_SAVADUR_PATH)
    connect_nas_share(NAS_PERSO_PATH)

    log("Chargement des tables de classification (tenants, assets, BT, EDL, factures)...")
    cls = build_classification()

    try:
        reponse = requests.get(f"{SUPABASE_URL}/storage/v1/bucket", headers=HEADERS, timeout=30)
        reponse.raise_for_status()
        espaces = sorted({b["id"] for b in reponse.json()} | set(BUCKETS))
        liste_ok = True
    except Exception as e:
        log(f"  ERREUR liste des espaces de stockage : {e}")
        espaces, liste_ok = BUCKETS, False

    verifies = copies = 0
    echecs = 0 if liste_ok else 1
    manquants = []
    anciens = lire_manifeste()
    listes = {}
    for bucket in espaces:
        try:
            log(f"Listage de {bucket}...")
            listes[bucket] = list_all_objects(bucket)
        except Exception as e:
            echecs += 1
            log(f"  ECHEC complet sur {bucket} (sera retente au prochain lancement) : {e}")
    for bucket, paths in listes.items():
        try:
            v, c, m = backup_bucket(bucket, cls, paths, anciens)
            verifies += v
            copies += c
            manquants += m
        except Exception as e:
            echecs += 1
            log(f"  ECHEC complet sur {bucket} (sera retente au prochain lancement) : {e}")

    # seulement si tout a ete liste et verifie : sinon on risquerait de retirer une copie encore utile
    if not echecs and not manquants:
        try:
            retirer_rejetes(anciens, {f"{b}/{p}" for b, paths in listes.items() for p in paths})
        except Exception as e:
            echecs += 1
            log(f"  ERREUR retrait des rejetes : {e}")
    if not SIMULATION:
        supprimer_dossiers_vides()
        try:
            ecrire_manifeste()
        except Exception as e:
            echecs += 1
            log(f"  ERREUR manifeste de restauration : {e}")

    for m in manquants:
        log(f"  MANQUANT : {m}")
    total = verifies + len(manquants)
    log(f"VERIFICATION : {verifies}/{total} fichiers presents a l'identique sur le NAS, {copies} copie(s) ce "
        f"passage, {len(manquants)} manquant(s), {echecs} controle(s) en echec.")
    log("Termine.")
    return 2 if manquants or echecs else 0


if __name__ == "__main__":
    sys.exit(main())
