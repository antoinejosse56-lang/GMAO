"""
Separe entre Studio et T2 les factures de menage d'Irene ADOU Saly (regle du 13/12/2026).

Lance toutes les heures par run_all.sh, apres import_factures. Une facture validee dans le GMAO en une seule ligne est
repartie d'apres le detail de son PDF : lignes « studio » -> Rue CALVIN - Studio, lignes « T2 » -> Rue CALVIN - T2 ;
les autres lignes (linge, blanchisserie) sont partagees par moitie. Le total du PDF doit etre egal au montant de la
ligne, sinon rien n'est modifie.

Une facture deja repartie (2 lignes ou plus sur le meme PDF) n'est jamais retouchee : une correction faite a la main
reste. Aucune ligne n'est supprimee : si le meme numero de facture existe deja sur un autre fichier, la ligne est
seulement signalee « DOUBLON PROBABLE » dans sa description.

Usage : python ventiler_menage.py [--simulation]
"""
import io
import os
import re
import sys
from collections import defaultdict

import pdfplumber
import requests
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SERVICE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
HEADERS = {"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}"}
HEADERS_W = {**HEADERS, "Content-Type": "application/json", "Prefer": "return=minimal"}
SIMULATION = "--simulation" in sys.argv

SIRET = "84910631500013"
STUDIO, T2 = "Rue CALVIN - Studio", "Rue CALVIN - T2"
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
        "novembre", "décembre"]
LIGNE = re.compile(r"^(.*?)\s+\d+,\d\d\s+\d[\d ]*,\d\d\s+(\d[\d ]*,\d\d)\s*$")
DOUBLON = "DOUBLON PROBABLE"


def log(msg):
    print(f"[ventiler-menage] {msg}")


def nombre(texte):
    return float(texte.replace(" ", "").replace(",", "."))


def lire(texte):
    """{numero, date, total, parts: {logement: montant}} ou None si ce n'est pas une facture lisible d'Irene."""
    if SIRET not in re.sub(r"\s", "", texte):
        return None
    numero = re.search(r"\bF-\d{4}-\d{3,5}\b", texte)
    date = re.search(r"\bLe (\d\d)-(\d\d)-(\d{4})", texte)
    total = re.search(r"Total HT : (\d[\d ]*,\d\d)", texte)
    if not total:
        return None
    total = nombre(total.group(1))
    parts, autres = defaultdict(float), 0.0
    for ligne in texte.splitlines():
        m = LIGNE.match(ligne.strip())
        if not m:
            continue
        libelle, montant = m.group(1).lower(), nombre(m.group(2))
        if "studio" in libelle:
            parts[STUDIO] += montant
        elif re.search(r"\bt2\b", libelle):
            parts[T2] += montant
        else:
            autres += montant
    if autres:
        parts[STUDIO] += round(autres / 2, 2)
        parts[T2] += round(autres - round(autres / 2, 2), 2)
    if not parts or abs(sum(parts.values()) - total) > 0.005:
        return None
    return {"numero": numero.group(0) if numero else None, "date": date.groups() if date else None,
            "total": total, "parts": {k: round(v, 2) for k, v in parts.items() if v > 0}, "autres": autres}


def periode(date):
    """La facture du debut d'un mois concerne le mois precedent."""
    if not date:
        return ""
    mois, annee = int(date[1]) - 1, int(date[2])
    if mois == 0:
        mois, annee = 12, annee - 1
    return f"{MOIS[mois - 1]} {annee}"


def texte_pdf(url):
    r = requests.get(url.replace("/object/public/", "/object/authenticated/"), headers=HEADERS, timeout=60)
    r.raise_for_status()
    with pdfplumber.open(io.BytesIO(r.content)) as pdf:
        return "\n".join(p.extract_text() or "" for p in pdf.pages)


def ecrire(methode, params, corps):
    if SIMULATION:
        return
    r = requests.request(methode, f"{SUPABASE_URL}/rest/v1/factures", params=params, headers=HEADERS_W,
                         json=corps, timeout=30)
    r.raise_for_status()


def main():
    r = requests.get(f"{SUPABASE_URL}/rest/v1/factures", headers=HEADERS, timeout=60, params={
        "select": "*", "or": "(fournisseur.ilike.*salou*,fournisseur.ilike.*adou*,fournisseur.ilike.*saly*)"})
    r.raise_for_status()
    lignes = r.json()
    par_pdf = defaultdict(list)
    for f in lignes:
        url = f.get("document_url") or ""
        if url.split("?")[0].lower().endswith(".pdf"):
            par_pdf[url].append(f)

    nb = 0
    for url, rows in par_pdf.items():
        if len(rows) != 1:
            continue  # deja reparti
        f = rows[0]
        if DOUBLON in (f.get("description") or ""):
            continue
        parts_attendues = None
        try:
            facture = lire(texte_pdf(url))
            if not facture or abs(float(f["montant_ttc"]) - facture["total"]) > 0.005:
                continue
            parts_attendues = facture["parts"]
            deja_bon = len(parts_attendues) == 1 and f.get("bien") in parts_attendues
            if deja_bon and (f.get("numero") or not facture["numero"]):
                continue
            autres_lignes = [x for x in lignes if x["id"] != f["id"] and x.get("document_url") != url
                             and facture["numero"] and x.get("numero") == facture["numero"]]
            if autres_lignes:
                log(f"ATTENTION {facture['numero']} deja enregistree : {f['date']} {f['montant_ttc']} signalee")
                ecrire("PATCH", {"id": f"eq.{f['id']}"},
                       {"description": f"{DOUBLON} ({facture['numero']}) {f.get('description') or ''}".strip()})
                nb += 1
                continue
            libelle = periode(facture["date"])
            (premier, montant), *reste = sorted(parts_attendues.items())
            commun = {"numero": facture["numero"]}
            # les nouvelles lignes d'abord : en cas de coupure, le total ne peut pas diminuer sans trace
            for bien, part in reste:
                nouvelle = {k: v for k, v in f.items() if k not in ("id", "created_at")}
                nouvelle.update(commun, bien=bien, montant_ttc=part, montant_ht=0,
                                description=f"Entretien {libelle} {bien.split(' - ')[-1]}".strip())
                ecrire("POST", None, nouvelle)
            patch = dict(commun, bien=premier, montant_ttc=montant)
            if reste or not f.get("description"):
                patch["description"] = f"Entretien {libelle} {premier.split(' - ')[-1]}".strip()
            ecrire("PATCH", {"id": f"eq.{f['id']}"}, patch)
            nb += 1
            detail = " + ".join(f"{b.split(' - ')[-1]} {m:g}" for b, m in sorted(parts_attendues.items()))
            log(f"{facture['numero']} ({f['montant_ttc']:g}) -> {detail}"
                + (f" (dont {facture['autres']:g} de linge partages)" if facture["autres"] else ""))
        except Exception as e:
            log(f"ERREUR {f.get('date')} {f.get('montant_ttc')} : {type(e).__name__} {str(e)[:160]}")
    log(f"{len(par_pdf)} facture(s) PDF vue(s), {nb} modification(s){' (simulation)' if SIMULATION else ''}.")


if __name__ == "__main__":
    main()
