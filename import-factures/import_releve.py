"""
Scan le dossier "Relevé de compte" sur le NAS (NAS_SAVADUR_PATH/Relevé de
compte/<Année>/<fichier>.ofx, ex: "01.26.Relevé CMB.ofx" pour janvier 2026,
depose a la main par l'utilisateur chaque debut de mois) et rapproche
automatiquement chaque operation avec la table `factures` (compte=savadur) :
pas d'etape de validation manuelle comme les autres pipelines (factures/
devis/documents) - une operation debit qui correspond exactement (au
centime) au montant TTC d'une facture non encore rapprochee est rapprochee
directement (rapproche=true, date_paiement completee si vide). Seules les
anomalies (aucune facture au bon montant, ou plusieurs candidates ambigues)
sont remontees pour un coup d'oeil humain, dans la table `releve_imports`
(affichee dans le GMAO, onglet Factures > SAVADUR).

Les operations credit (loyers, CAF, eau) sont comparees automatiquement aux
donnees deja saisies, sans jamais modifier rent_payments (paye a des effets de
bord ailleurs dans l'appli - quittances, dette locataire) :
  - part locataire (locataire_part a la date date_loc, +/- 6 jours) ;
  - CAF (somme des `caf` d'un meme locataire partageant la meme date_caf :
    un versement unique couvrant 2 mois porte la meme date sur les 2 mois) ;
  - facture d'eau (releves : (nouvel_index - ancien_index) x prix_unitaire),
    seule ou ajoutee au loyer du meme locataire.
Seuls les loyers VALIDES (paye=true) sont consideres comme rapproches ; un
credit qui ne correspond qu'a une quittance non validee, a plusieurs
candidats ou a rien reste en anomalie, avec un champ `suggestion`. Un releve
d'eau impayé retrouve de facon unique est marque paye (comme le lien manuel).
Les credits rapproches sont gardes dans le rapport sous le type
`credit_rapproche` (trace, non affiche comme a traiter).
Mode `--recalcul-credits` : rejoue ce controle sur les anomalies credit des
rapports deja importes (avec --simulation : n'ecrit rien).

Idempotent par nom de fichier : un fichier deja prefixe "Importée " (marque
apres traitement, directement dans son dossier final - pas de dossier de
transit separe ici, contrairement aux autres pipelines) n'est jamais
retraite.

Usage :
    pip install -r requirements.txt
    python import_releve.py

A lancer periodiquement via le Planificateur de taches Windows, en parallele
des autres pipelines (meme dependances : SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY/
NAS_SAVADUR_PATH/NAS_USER/NAS_PASSWORD, deja dans .env).
"""
import csv
import itertools
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv

from nas_naming import dubail_filter

load_dotenv()

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
NAS_SAVADUR_PATH = os.environ.get("NAS_SAVADUR_PATH", "")
NAS_USER = os.environ.get("NAS_USER", "")
NAS_PASSWORD = os.environ.get("NAS_PASSWORD", "")

SIMULATION = "--simulation" in sys.argv   # n'ecrit rien : affiche seulement ce qui serait rapproche
TABLE = "releve_imports"
IMPORT_MARKER = "Importée "

HEADERS = {
    "apikey": SERVICE_KEY,
    "Authorization": f"Bearer {SERVICE_KEY}",
    "Content-Type": "application/json",
}


def log(msg):
    try:
        print(f"[import-releve] {msg}")
    except UnicodeEncodeError:   # console Windows en cp1252 : jamais bloquant
        print(f"[import-releve] {msg}".encode("ascii", "replace").decode())


def connect_nas_share(unc_path):
    """Meme mecanisme que les autres scripts de ce dossier (duplique,
    scripts independants) : authentifie la session Windows sur le partage
    NAS avant tout acces fichier."""
    if os.name != "nt" or not unc_path:  # Windows seulement : sur le NAS (Linux) les partages sont des dossiers locaux
        return
    result = subprocess.run(
        ["net", "use", unc_path, NAS_PASSWORD, f"/user:{NAS_USER}"],
        capture_output=True, text=True,
    )
    combined = (result.stdout + result.stderr).lower()
    if result.returncode != 0 and "déjà" not in combined and "already" not in combined and "multiple" not in combined:
        log(f"  ATTENTION connexion NAS ({unc_path}) : {result.stdout.strip()} {result.stderr.strip()}")


def parse_ofx(path: Path):
    """Parseur minimaliste pour l'OFX 1.x/SGML (tags non fermes, une valeur
    par ligne) tel qu'exporte par CMB en ligne - pas de dependance externe,
    la structure est reguliere et simple a extraire par regex."""
    text = path.read_text(encoding="cp1252", errors="replace")
    period_start = _tag(text, "DTSTART")
    period_end = _tag(text, "DTEND")
    txns = []
    for block in re.findall(r"<STMTTRN>(.*?)</STMTTRN>", text, re.S):
        date_str = _tag(block, "DTPOSTED")
        amount_str = _tag(block, "TRNAMT")
        if not date_str or not amount_str:
            continue
        txns.append({
            "type": _tag(block, "TRNTYPE"),
            "date": datetime.strptime(date_str[:8], "%Y%m%d").date(),
            "amount": float(amount_str),
            "name": (_tag(block, "NAME") or "").strip(),
            "fitid": _tag(block, "FITID"),
        })
    period_start = datetime.strptime(period_start[:8], "%Y%m%d").date() if period_start else None
    period_end = datetime.strptime(period_end[:8], "%Y%m%d").date() if period_end else None
    return period_start, period_end, txns


def parse_csv(path: Path):
    """Export CSV CMB (";" - colonnes Date operation;Date valeur;Libelle;Debit;Credit,
    montants a virgule decimale, une ligne vide apres l'entete). Renvoie le
    meme format que parse_ofx : type DEBIT/CREDIT, montant signe."""
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")

    def num(v):
        v = (v or "").strip().replace(" ", "").replace(",", ".")
        return float(v) if v else None

    txns = []
    for row in csv.reader(text.splitlines(), delimiter=";"):
        if len(row) < 4 or not re.match(r"\d{2}/\d{2}/\d{4}$", row[0].strip()):
            continue
        debit = num(row[3]); credit = num(row[4]) if len(row) > 4 else None
        if debit is None and credit is None:
            continue
        amount = -abs(debit) if debit is not None else abs(credit)
        txns.append({
            "type": "DEBIT" if amount < 0 else "CREDIT",
            "date": datetime.strptime(row[0].strip(), "%d/%m/%Y").date(),
            "amount": amount,
            "name": row[2].strip(),
            "fitid": None,
        })
    dates = [t["date"] for t in txns]
    return (min(dates) if dates else None), (max(dates) if dates else None), txns


def _tag(text, tag):
    m = re.search(rf"<{tag}>([^\r\n<]*)", text)
    return m.group(1).strip() if m else None


def fetch_savadur_factures():
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/factures",
        params={"compte": "eq.savadur", "select": "id,date,fournisseur,montant_ttc,rapproche,date_paiement,rapprochements"},
        headers=HEADERS, timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def fetch_savadur_tenant_names():
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/tenants",
        params={"select": "nom,logement,actif"},
        headers=HEADERS, timeout=30,
    )
    resp.raise_for_status()
    return [
        t["nom"] for t in resp.json()
        if t.get("actif", True) is not False and dubail_filter(t.get("logement") or "")
        and t.get("nom")
    ]


def fetch_recurring_expenses() -> dict:
    """Prelevements recurrents deja reconnus (voir add_recurring_expenses.sql) -
    cle (libelle bancaire exact, montant) pour un lookup direct par operation."""
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/recurring_expenses",
        params={"compte": "eq.savadur", "actif": "eq.true", "select": "*"},
        headers=HEADERS, timeout=30,
    )
    resp.raise_for_status()
    return {(r["libelle"].strip(), round(float(r["montant"]), 2)): r for r in resp.json()}


def update_facture(facture_id, patch):
    if SIMULATION:
        return
    resp = requests.patch(
        f"{SUPABASE_URL}/rest/v1/factures?id=eq.{facture_id}",
        headers=HEADERS, json=patch, timeout=30,
    )
    if resp.status_code not in (200, 204):
        raise RuntimeError(f"update facture {facture_id} echoue ({resp.status_code}) : {resp.text[:300]}")


def insert_report(row):
    if SIMULATION:
        return
    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/{TABLE}",
        headers={**HEADERS, "Prefer": "return=minimal"},
        json=row, timeout=30,
    )
    if resp.status_code not in (200, 201, 204):
        raise RuntimeError(f"insert {TABLE} echoue ({resp.status_code}) : {resp.text[:300]}")


def match_debit(txn, unrapprochees):
    """Renvoie (facture_matchee_ou_None, candidats_ambigus). Le montant TTC
    d'une facture est toujours positif, TRNAMT d'un debit est negatif.

    Rapprochement automatique UNIQUEMENT si un seul candidat a ce montant :
    des lors qu'il y en a plusieurs (charge recurrente a montant fixe, ex.
    contrat d'entretien mensuel identique) on ne devine pas lequel via la
    date - une facture est datee a la discretion du fournisseur (souvent fin
    de mois pour un service en cours), pas forcement le jour le plus proche
    du prelevement reel ; deviner par ecart de jours a deja produit un faux
    rapprochement sur le mauvais mois. Mieux vaut remonter tous les candidats
    et laisser un humain choisir en 1 clic dans le GMAO."""
    amount = abs(txn["amount"])
    candidates = [f for f in unrapprochees if not f.get("rapproche") and f.get("montant_ttc") is not None and abs(float(f["montant_ttc"]) - amount) < 0.01]
    if not candidates:
        return None, []
    if len(candidates) == 1:
        return candidates[0], []
    return None, candidates


def _tokens(text):
    return {w for w in re.findall(r"[a-z]{4,}", (text or "").lower()) if w not in {"carte", "vire", "viremen", "prlv", "paiement"}}


def match_group(txn, unrapprochees):
    """Paiement groupe (ex. une commande Amazon reglee en un debit pour
    plusieurs factures) : cherche, parmi les factures non rapprochees dont le
    fournisseur apparait dans le libelle bancaire (ou l'inverse), une
    combinaison de 2 a 5 factures dont la somme TTC fait exactement le
    montant debite. Renvoie la liste si UNE SEULE combinaison convient, sinon
    ([], nb_combinaisons) - dans ce cas on laisse un humain trancher."""
    amount = round(abs(txn["amount"]), 2)
    toks = _tokens(txn["name"])
    pool = []
    for f in unrapprochees:
        four = (f.get("fournisseur") or "").lower()
        if f.get("rapproche") or f.get("montant_ttc") is None or float(f["montant_ttc"]) <= 0 or float(f["montant_ttc"]) >= amount:
            continue
        if toks & _tokens(four) or any(t in four for t in toks):
            pool.append(f)
    pool = pool[:20]
    found = []
    for n in range(2, 6):
        for combo in itertools.combinations(pool, n):
            if abs(sum(float(f["montant_ttc"]) for f in combo) - amount) < 0.01:
                found.append(list(combo))
    return (found[0], 1) if len(found) == 1 else ([], len(found))


def apply_recurring(txn, rule, factures_by_id):
    """Applique une regle deja reconnue (recurring_expenses) a une operation :
    renvoie True si l'operation est bien prise en compte (echeancier sans
    facture, ou facture liee avec encore du solde disponible), False si la
    regle existe mais ne peut pas s'appliquer ce mois-ci (facture liee deja
    soldee - probablement une nouvelle annee sans facture encore attachee) et
    que l'operation doit donc repasser par le rapprochement normal."""
    if rule["mode"] == "echeancier":
        return True
    facture = factures_by_id.get(rule.get("facture_id"))
    if not facture:
        return False
    rapprochements = list(facture.get("rapprochements") or [])
    deja = sum(float(x.get("montant") or 0) for x in rapprochements)
    montant_ttc = float(facture.get("montant_ttc") or 0)
    if deja >= montant_ttc - 0.01:
        return False  # facture deja soldee, la regle doit etre mise a jour cote GMAO
    rapprochements.append({"montant": abs(txn["amount"]), "date": txn["date"].isoformat(), "recurring_expense_id": rule["id"]})
    total = sum(float(x.get("montant") or 0) for x in rapprochements)
    patch = {"rapprochements": rapprochements, "rapproche": total >= montant_ttc - 0.01}
    if not facture.get("date_paiement"):
        patch["date_paiement"] = txn["date"].isoformat()
    update_facture(facture["id"], patch)
    facture.update(patch)
    return True


def known_rapprochements(factures):
    """Debits deja rattaches a une facture (par un import precedent ou a la
    main) : {(date ISO, montant): nombre}. Deux releves qui se chevauchent
    (ex. export complet + export d'un mois) ne doivent pas re-signaler comme
    'sans facture' une operation deja traitee."""
    known = {}
    for f in factures:
        for r in f.get("rapprochements") or []:
            try:
                key = (str(r.get("date"))[:10], round(abs(float(r.get("montant"))), 2))
            except (TypeError, ValueError):
                continue
            known[key] = known.get(key, 0) + 1
    return known


# ---------------------------------------------------------------- credits ---
CREDIT_WINDOW_DAYS = 6          # ecart accepte entre la date saisie et celle de la banque
WATER_DELAY_DAYS = 150          # un releve d'eau peut etre regle jusqu'a ~5 mois apres sa date


def fetch_paged(table, params):
    out, offset = [], 0
    while True:
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/{table}",
            params=params, headers={**HEADERS, "Range": f"{offset}-{offset + 999}"}, timeout=60,
        )
        resp.raise_for_status()
        rows = resp.json()
        out.extend(rows)
        if len(rows) < 1000:
            return out
        offset += 1000


def _fold(text):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", (text or "").lower()) if unicodedata.category(c) != "Mn")


def _name_tokens(text):
    return {w for w in re.findall(r"[a-z]{4,}", _fold(text))} - {"vire", "viremen", "virement", "inst", "monsieur", "madame", "mme", "loyer", "sarl", "restaurant", "japonai"}


def fetch_credit_context():
    tenants = {t["id"]: t for t in fetch_paged("tenants", {"select": "id,nom,logement,actif,caution,caution_recue_date"})}
    since = (datetime.now().date() - timedelta(days=500)).year - 1   # un loyer de l'annee precedente peut etre regle en janvier
    rent = fetch_paged("rent_payments", {
        "select": "id,tenant_id,annee,mois,mois_num,locataire_part,caf,date_loc,date_caf,paye",
        "annee": f"gte.{since}",
    })
    compteurs = {c["id"]: c for c in fetch_paged("compteurs", {"select": "id,name,tenant_id"}) if c.get("tenant_id")}
    releves = []
    for r in fetch_paged("releves", {"select": "id,compteur_id,date,ancien_index,nouvel_index,prix_unitaire,paye,facture_envoyee"}):
        c = compteurs.get(r["compteur_id"])
        if not c or r.get("ancien_index") is None or r.get("nouvel_index") is None or r.get("prix_unitaire") is None:
            continue
        amount = round((float(r["nouvel_index"]) - float(r["ancien_index"])) * float(r["prix_unitaire"]), 2)
        if amount <= 0.005:
            continue
        releves.append({"id": r["id"], "tenant_id": c["tenant_id"], "date": datetime.strptime(r["date"][:10], "%Y-%m-%d").date(),
                        "amount": amount, "paye": bool(r.get("paye")), "name": c.get("name")})
    return {"tenants": tenants, "rent": rent, "releves": releves, "used": set()}


def _d(value):
    return datetime.strptime(value[:10], "%Y-%m-%d").date() if value else None


def _fmt(n):
    return f"{n:.2f}".replace(".", ",") + " €"


def _credit_candidates(txn, ctx):
    d = txn["date"]
    tenants = ctx["tenants"]
    tname = lambda tid: (tenants.get(tid) or {}).get("nom") or "?"
    cands = []
    loyers_by_tenant = {}
    for r in ctx["rent"]:
        dl = _d(r.get("date_loc"))
        if dl and float(r.get("locataire_part") or 0) > 0.005 and abs((d - dl).days) <= CREDIT_WINDOW_DAYS:
            c = {"kind": "loyer", "tenant_id": r["tenant_id"], "amount": round(float(r["locataire_part"]), 2), "date": dl,
                 "ord": (r.get("annee") or 0, r.get("mois_num") or 0),
                 "validated": bool(r["paye"]), "key": ("loyer", r["id"]), "releves": [],
                 "label": f"Part locataire {r['mois']} {r['annee']} — {tname(r['tenant_id'])}"}
            cands.append(c)
            loyers_by_tenant.setdefault(r["tenant_id"], []).append(c)
    groups = {}
    for r in ctx["rent"]:
        dc = _d(r.get("date_caf"))
        if dc and float(r.get("caf") or 0) > 0.005 and abs((d - dc).days) <= CREDIT_WINDOW_DAYS:
            groups.setdefault((r["tenant_id"], dc), []).append(r)
    for (tid, dc), rows in groups.items():
        cands.append({"kind": "caf", "tenant_id": tid, "amount": round(sum(float(x["caf"]) for x in rows), 2), "date": dc,
                      "validated": all(x["paye"] for x in rows), "key": ("caf",) + tuple(sorted(x["id"] for x in rows)), "releves": [],
                      "rows": rows,
                      "label": "Part CAF " + " + ".join(f"{x['mois']} {x['annee']}" for x in rows) + f" — {tname(tid)}"})
    water = {}
    for rel in ctx["releves"]:
        if -5 <= (d - rel["date"]).days <= WATER_DELAY_DAYS:
            water.setdefault(rel["tenant_id"], []).append(rel)
    for tid, rels in water.items():
        unpaid = [x for x in rels if not x["paye"]]
        for n in range(1, min(3, len(unpaid)) + 1):
            for combo in itertools.combinations(unpaid, n):
                total = round(sum(x["amount"] for x in combo), 2)
                lab = f"Facture d'eau — {tname(tid)}" + (f" ({n} relevés)" if n > 1 else "")
                cands.append({"kind": "eau", "tenant_id": tid, "amount": total, "date": None, "validated": True,
                              "key": ("eau",) + tuple(sorted(x["id"] for x in combo)), "releves": [x["id"] for x in combo], "label": lab})
                for base in loyers_by_tenant.get(tid, []):
                    cands.append({"kind": "loyer+eau", "tenant_id": tid, "amount": round(base["amount"] + total, 2), "date": base["date"],
                                  "validated": base["validated"], "key": base["key"] + ("eau",) + tuple(sorted(x["id"] for x in combo)),
                                  "releves": [x["id"] for x in combo], "label": base["label"] + " + " + lab})
        for x in rels:
            if x["paye"]:   # deja marque paye : rapprochement sans ecriture
                cands.append({"kind": "eau", "tenant_id": tid, "amount": x["amount"], "date": None, "validated": True,
                              "key": ("eau", x["id"]), "releves": [], "label": f"Facture d'eau (déjà marquée payée) — {tname(tid)}"})
    return cands


def tname_of(ctx, tenant_id):
    return (ctx["tenants"].get(tenant_id) or {}).get("nom") or "?"


def match_credit(txn, ctx):
    """Renvoie un dict {status, label|suggestion, releves}. status :
    'rapproche' (loyer valide / CAF / eau retrouve de facon unique),
    'suggestion' (correspondance non validee, ambigue ou partielle),
    'inconnu' (rien)."""
    amount = round(abs(txn["amount"]), 2)
    toks = _name_tokens(txn["name"])
    tenants = ctx["tenants"]
    cands = [c for c in _credit_candidates(txn, ctx) if abs(c["amount"] - amount) < 0.01 and c["key"] not in ctx["used"]]
    # payeur nomme = un locataire precis : ne jamais associer son virement a la part d'un autre locataire
    payeurs = {t["id"] for t in tenants.values() if toks & _name_tokens(t.get("nom"))}
    if payeurs:
        cands = [c for c in cands if c["tenant_id"] in payeurs]
    name_ok = lambda c: bool(toks & _name_tokens((tenants.get(c["tenant_id"]) or {}).get("nom")))
    pool = [c for c in cands if c["validated"]] or cands
    if len(pool) > 1:
        exact = [c for c in pool if c["date"] == txn["date"]]
        pool = exact or pool
    if len(pool) > 1:
        named = [c for c in pool if name_ok(c)]
        pool = named or pool
    if len(pool) > 1:
        # deux candidats equivalents (meme locataire/part) : rien ne les distingue
        return {"status": "suggestion", "suggestion": "Plusieurs possibilités : " + " / ".join(c["label"] for c in pool[:4])}
    if pool:
        c = pool[0]
        payeur = "" if (name_ok(c) or c["kind"] == "caf") else f" (payeur « {txn['name']} » ≠ locataire)"
        if c["validated"]:
            ctx["used"].add(c["key"])
            return {"status": "rapproche", "label": c["label"] + payeur, "releves": c["releves"]}
        return {"status": "suggestion", "suggestion": f"Correspond à : {c['label']} — quittance non validée dans le GMAO{payeur}"}
    # un meme virement CAF peut regrouper plusieurs locataires (une ligne CAF par locataire, meme date) :
    # chercher une combinaison de 2 a 4 locataires dont la somme egale le virement
    if re.search(r"\bcaf\b", txn["name"], re.I):
        cafs = [c for c in _credit_candidates(txn, ctx) if c["kind"] == "caf" and c["key"] not in ctx["used"]]
        par_date = {}
        for c in cafs:
            par_date.setdefault(c["date"], []).append(c)
        combos = []
        for lst in par_date.values():
            for n in range(2, min(4, len(lst)) + 1):
                for combo in itertools.combinations(lst, n):
                    if len({c["tenant_id"] for c in combo}) == n and abs(sum(c["amount"] for c in combo) - amount) < 0.01:
                        combos.append(combo)
        if len(combos) == 1:
            combo = combos[0]
            label = "Virement CAF groupé : " + " + ".join(c["label"] for c in combo)
            if all(c["validated"] for c in combo):
                for c in combo:
                    ctx["used"].add(c["key"])
                return {"status": "rapproche", "label": label, "releves": []}
            return {"status": "suggestion", "suggestion": f"Correspond à : {label} — quittance non validée dans le GMAO"}
        if len(combos) > 1:
            return {"status": "suggestion", "suggestion": "Plusieurs regroupements possibles : " + " / ".join(" + ".join(c["label"] for c in cb) for cb in combos[:3])}
    # un locataire peut regler plusieurs mois en un seul virement (arrieres, 2 a 4 mois) :
    # chercher une combinaison unique de parts locataire du meme locataire dont la somme egale le virement
    if not re.search(r"\bcaf\b", txn["name"], re.I):
        loyers = [c for c in _credit_candidates(txn, ctx) if c["kind"] == "loyer" and c["key"] not in ctx["used"]]
        par_loc = {}
        for c in loyers:
            if payeurs and c["tenant_id"] not in payeurs:
                continue
            par_loc.setdefault(c["tenant_id"], []).append(c)
        combos = []
        for lst in par_loc.values():
            for n in range(2, min(4, len(lst)) + 1):
                for combo in itertools.combinations(lst, n):
                    if abs(sum(c["amount"] for c in combo) - amount) < 0.01:
                        combos.append(combo)
        if len(combos) > 1:   # plusieurs possibilites : la plus longue serie de mois, puis les mois les plus anciens
            nmax = max(len(cb) for cb in combos)
            combos = [cb for cb in combos if len(cb) == nmax]
            if len(combos) > 1 and len({cb[0]["tenant_id"] for cb in combos}) == 1:
                combos = [sorted(combos, key=lambda cb: sorted(c["ord"] for c in cb))[0]]
        if len(combos) == 1:
            combo = combos[0]
            label = "Loyers réglés ensemble : " + " + ".join(c["label"].replace("Part locataire ", "", 1).split(" — ")[0] for c in combo) \
                + " — " + tname_of(ctx, combo[0]["tenant_id"])
            if not (toks & _name_tokens(tname_of(ctx, combo[0]["tenant_id"]))):
                label += f" (payeur « {txn['name']} » ≠ locataire)"
            if all(c["validated"] for c in combo):
                for c in combo:
                    ctx["used"].add(c["key"])
                return {"status": "rapproche", "label": label, "releves": []}
            return {"status": "suggestion", "suggestion": f"Correspond à : {label} — quittance non validée dans le GMAO"}
    # rien d'identique : pour un credit CAF, montrer ce qui a ete saisi pour aider au controle
    if re.search(r"\bcaf\b", txn["name"], re.I):
        near = {}
        for r in ctx["rent"]:
            dc = _d(r.get("date_caf"))
            if dc and float(r.get("caf") or 0) > 0.005 and abs((txn["date"] - dc).days) <= CREDIT_WINDOW_DAYS:
                near.setdefault(r["tenant_id"], []).append(r)
        if near:
            txt = "; ".join(f"{(tenants.get(t) or {}).get('nom', '?')} : " + " + ".join(f"{x['mois']} {x['annee']} {_fmt(float(x['caf']))}" for x in rows)
                            + f" = {_fmt(sum(float(x['caf']) for x in rows))}" for t, rows in near.items())
            return {"status": "suggestion", "suggestion": f"CAF saisie à cette date : {txt} — reçu {_fmt(amount)}"}
    named = [t for t in tenants.values() if toks & _name_tokens(t.get("nom"))]
    # depot de garantie : montant egal a la caution de la fiche, pas encore marquee recue
    cau = [t for t in (named or tenants.values()) if t.get("caution") and abs(float(t["caution"]) - amount) < 0.01
           and not t.get("caution_recue_date") and t.get("actif") is not False]
    if cau and (named or len(cau) == 1) and not re.search(r"\bcaf\b", txn["name"], re.I):
        return {"status": "suggestion", "suggestion": f"Correspond au dépôt de garantie de {cau[0]['nom']} ({_fmt(amount)}) — à lier en « Dépôt de garantie »"}
    if named:
        return {"status": "suggestion", "suggestion": f"Payeur reconnu ({named[0]['nom']}) mais montant/date différents de la part locataire, CAF ou eau saisies"}
    return {"status": "inconnu"}


def apply_water_paid(releve_ids):
    if SIMULATION:
        return
    for rid in releve_ids:
        resp = requests.patch(f"{SUPABASE_URL}/rest/v1/releves?id=eq.{rid}", headers=HEADERS, json={"paye": True}, timeout=30)
        if resp.status_code not in (200, 204):
            raise RuntimeError(f"update releve {rid} echoue ({resp.status_code}) : {resp.text[:200]}")


def credit_anomaly(txn, res):
    a = {"type": "credit_non_identifie", "date": txn["date"].isoformat(), "montant": txn["amount"], "libelle": txn["name"]}
    if res.get("suggestion"):
        a["suggestion"] = res["suggestion"]
    return a


def credit_ok_entry(txn, res):
    return {"type": "credit_rapproche", "date": txn["date"].isoformat(), "montant": txn["amount"], "libelle": txn["name"],
            "parts": [res["label"]] + ([f"{len(res['releves'])} relevé(s) d'eau marqué(s) payé(s)"] if res.get("releves") else [])}


def recalcul_credits():
    """Rejoue le controle sur les anomalies credit des rapports deja importes."""
    ctx = fetch_credit_context()
    deja_connus = known_rapprochements(fetch_savadur_factures())
    reports = fetch_paged(TABLE, {"select": "id,fichier_nom,periode_debut,anomalies,nb_credits_non_identifies,nb_debits_sans_facture,nb_ambigus", "order": "periode_debut"})
    for rep in reports:
        anomalies = rep.get("anomalies") or []
        if not any(a.get("type") in ("credit_non_identifie", "debit_sans_facture", "ambigu") for a in anomalies):
            continue
        new, changed, nb = [], False, rep.get("nb_credits_non_identifies") or 0
        nb_sf, nb_amb = rep.get("nb_debits_sans_facture") or 0, rep.get("nb_ambigus") or 0
        for a in anomalies:
            if a.get("type") in ("debit_sans_facture", "ambigu"):
                kkey = (str(a.get("date"))[:10], round(abs(float(a["montant"])), 2))
                if deja_connus.get(kkey, 0) > 0:     # deja rapproche a une facture : retirer de la liste a traiter
                    deja_connus[kkey] -= 1
                    if a["type"] == "debit_sans_facture":
                        nb_sf = max(0, nb_sf - 1)
                    else:
                        nb_amb = max(0, nb_amb - 1)
                    changed = True
                    log(f"  [{rep['periode_debut']}] {a['date']} {a['montant']:>9} {a['libelle'][:34]:34} => deja rapproche a une facture (retire)")
                    continue
                new.append(a)
                continue
            if a.get("type") != "credit_non_identifie" or a.get("parts"):
                new.append(a)
                continue
            txn = {"date": _d(a["date"]), "amount": float(a["montant"]), "name": a.get("libelle") or "", "type": "CREDIT"}
            res = match_credit(txn, ctx)
            if res["status"] == "rapproche":
                apply_water_paid(res.get("releves") or [])
                new.append(credit_ok_entry(txn, res))
                nb = max(0, nb - 1)
                changed = True
                log(f"  [{rep['periode_debut']}] {a['date']} {a['montant']:>9} {a['libelle'][:34]:34} -> {res['label']}")
            else:
                if res.get("suggestion") and res["suggestion"] != a.get("suggestion"):
                    a = {**a, "suggestion": res["suggestion"]}
                    changed = True
                new.append(a)
                log(f"  [{rep['periode_debut']}] {a['date']} {a['montant']:>9} {a['libelle'][:34]:34} => reste a traiter{(' : ' + res['suggestion']) if res.get('suggestion') else ''}")
        if changed and not SIMULATION:
            resp = requests.patch(f"{SUPABASE_URL}/rest/v1/{TABLE}?id=eq.{rep['id']}", headers=HEADERS,
                                  json={"anomalies": new,
                                        "nb_credits_non_identifies": sum(1 for a in new if a.get("type") == "credit_non_identifie"),
                                        "nb_debits_sans_facture": sum(1 for a in new if a.get("type") == "debit_sans_facture"),
                                        "nb_ambigus": sum(1 for a in new if a.get("type") == "ambigu")}, timeout=30)
            if resp.status_code not in (200, 204):
                raise RuntimeError(f"update rapport {rep['id']} echoue ({resp.status_code}) : {resp.text[:200]}")


def process_file(path: Path, tenant_names: list):
    log(f"Traitement : {path.name}")
    period_start, period_end, txns = (parse_csv(path) if path.suffix.lower() == ".csv" else parse_ofx(path))
    factures = fetch_savadur_factures()
    factures_by_id = {f["id"]: f for f in factures}
    recurring = fetch_recurring_expenses()
    # Le rapprochement bancaire n'a demarre qu'en 2026 : une facture plus
    # ancienne que ~12 mois n'a plus de raison d'etre proposee comme
    # candidate (evite aussi qu'une vieille facture ne soit retenue par
    # coincidence de montant comme seul candidat "sur - donc auto-rapprochee
    # a tort).
    # La fenetre part de la periode du releve et non d'aujourd'hui (13/12/2026) : un releve
    # d'une annee passee ne doit pas etre rapproche avec des factures recentes au meme montant.
    fin = period_end or datetime.now().date()
    mini = min((period_start or fin) - timedelta(days=90), fin - timedelta(days=365))
    maxi = fin + timedelta(days=45)
    unrapprochees = [
        f for f in factures
        if not f.get("rapproche") and (not f.get("date") or mini <= datetime.strptime(f["date"][:10], "%Y-%m-%d").date() <= maxi)
    ]

    anomalies = []
    nb_rapproches = 0
    nb_sans_facture = 0
    nb_ambigus = 0
    nb_credits_non_identifies = 0
    nb_credits_rapproches = 0
    nb_recurrents_connus = 0
    credit_ctx = fetch_credit_context()

    deja_connus = known_rapprochements(factures)
    nb_deja = 0
    for txn in txns:
        if txn["type"] == "DEBIT":
            kkey = (txn["date"].isoformat(), round(abs(txn["amount"]), 2))
            if deja_connus.get(kkey, 0) > 0:     # deja rapproche (autre releve ou main) : rien a refaire
                deja_connus[kkey] -= 1
                nb_deja += 1
                continue
            rule = recurring.get((txn["name"].strip(), round(abs(txn["amount"]), 2)))
            if rule and apply_recurring(txn, rule, factures_by_id):
                nb_recurrents_connus += 1
                continue
            match, ambigus = match_debit(txn, unrapprochees)
            if match:
                rapprochements = list(match.get("rapprochements") or []) + [{"montant": abs(txn["amount"]), "date": txn["date"].isoformat()}]
                patch = {"rapproche": True, "rapprochements": rapprochements}
                if not match.get("date_paiement"):
                    patch["date_paiement"] = txn["date"].isoformat()
                update_facture(match["id"], patch)
                match.update(patch)  # ne plus le proposer a un autre txn du meme releve
                nb_rapproches += 1
            elif not ambigus and match_group(txn, unrapprochees)[0]:
                groupe = match_group(txn, unrapprochees)[0]
                gtotal = round(abs(txn["amount"]), 2)
                gid = f"groupe-{txn['date'].isoformat()}-{gtotal:.2f}"
                for g in groupe:
                    rapprochements = list(g.get("rapprochements") or []) + [{"montant": float(g["montant_ttc"]), "date": txn["date"].isoformat(), "groupe": True,
                                                                             "groupe_id": gid, "groupe_total": gtotal, "groupe_libelle": txn["name"]}]
                    patch = {"rapproche": True, "rapprochements": rapprochements}
                    if not g.get("date_paiement"):
                        patch["date_paiement"] = txn["date"].isoformat()
                    update_facture(g["id"], patch)
                    g.update(patch)
                nb_rapproches += len(groupe)
                log(f"  Paiement groupe {txn['name']} {txn['amount']} : {len(groupe)} factures ({', '.join(str(g.get('fournisseur')) + ' ' + str(g.get('montant_ttc')) for g in groupe)})")
            elif ambigus:
                nb_ambigus += 1
                anomalies.append({
                    "type": "ambigu",
                    "date": txn["date"].isoformat(),
                    "montant": txn["amount"],
                    "libelle": txn["name"],
                    "candidats": [{"id": c["id"], "fournisseur": c.get("fournisseur"), "date": c.get("date")} for c in ambigus[:5]],
                })
            else:
                nb_sans_facture += 1
                anomalies.append({
                    "type": "debit_sans_facture",
                    "date": txn["date"].isoformat(),
                    "montant": txn["amount"],
                    "libelle": txn["name"],
                })
        elif txn["type"] == "CREDIT":
            res = match_credit(txn, credit_ctx)
            if res["status"] == "rapproche":
                apply_water_paid(res.get("releves") or [])
                nb_credits_rapproches += 1
                anomalies.append(credit_ok_entry(txn, res))
                log(f"  Credit {txn['date']} {txn['amount']} {txn['name']} -> {res['label']}")
            else:
                nb_credits_non_identifies += 1
                anomalies.append(credit_anomaly(txn, res))

    insert_report({
        "compte": "savadur",
        "fichier_nom": path.name,
        "chemin_relatif": str(path.relative_to(Path(NAS_SAVADUR_PATH))),
        "periode_debut": period_start.isoformat() if period_start else None,
        "periode_fin": period_end.isoformat() if period_end else None,
        "nb_operations": len(txns),
        "nb_debits_rapproches": nb_rapproches,
        "nb_debits_sans_facture": nb_sans_facture,
        "nb_ambigus": nb_ambigus,
        "nb_credits_non_identifies": nb_credits_non_identifies,
        "nb_recurrents_connus": nb_recurrents_connus,
        "anomalies": anomalies,
    })
    log(f"  -> {nb_rapproches} rapprochee(s), {nb_recurrents_connus} recurrent(s) reconnu(s), {nb_sans_facture} sans facture, {nb_ambigus} ambigu(s), {nb_deja} deja rapproche(s) ailleurs, {nb_credits_rapproches} credit(s) rapproche(s), {nb_credits_non_identifies} credit(s) a traiter")

    if SIMULATION:
        return
    marked = path.with_name(IMPORT_MARKER + path.name)
    path.rename(marked)
    log(f"  Renomme : {marked.name}")


def main():
    if not SUPABASE_URL or not SERVICE_KEY:
        sys.exit("SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY manquants dans .env")
    if "--recalcul-credits" in sys.argv:
        recalcul_credits()
        return
    if not NAS_SAVADUR_PATH:
        sys.exit("NAS_SAVADUR_PATH manquant dans .env")

    connect_nas_share(NAS_SAVADUR_PATH)
    releves_root = Path(NAS_SAVADUR_PATH) / "Relevé de compte"
    if not releves_root.is_dir():
        sys.exit(f"Dossier introuvable ou inaccessible : {releves_root}")

    candidates = [
        p for p in sorted(list(releves_root.glob("*/*.ofx")) + list(releves_root.glob("*/*.csv")))
        if p.is_file() and not p.name.startswith(IMPORT_MARKER)
    ]
    log(f"{len(candidates)} releve(s) a traiter dans {releves_root}")
    if not candidates:
        return

    tenant_names = fetch_savadur_tenant_names()
    for p in candidates:
        try:
            process_file(p, tenant_names)
        except Exception as e:
            log(f"  ERREUR inattendue sur {p.name} : {e}")


if __name__ == "__main__":
    main()
