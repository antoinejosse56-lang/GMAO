"""
Copie sur le PC (Bureau) les factures recues par mail, pour les importer de temps en temps dans Dext.

Les imports GMAO tournent sur le NAS : import_mailbox.py y depose chaque facture recue dans
\\\\192.168.1.118\\Documents GMAO Perso\\_En_cours\\A mettre dans Dext\\<Savadur|Perso>\\ et import_factures.py
prefixe le fichier "[GMAO OK]" des qu'il est enregistre dans le GMAO. Ce script (a lancer sur le PC, pas sur le NAS)
recopie ces fichiers vers  Bureau\\A mettre dans Dext\\<Savadur|Perso>\\  :
  - seulement les fichiers deja prefixes "[GMAO OK]" (donc deja en securite dans le GMAO) ;
  - un fichier n'est copie qu'UNE fois (liste dans .dext_deja_copies.json, dans le dossier du Bureau) : une fois
    importe dans Dext puis supprime du Bureau, il ne revient pas ;
  - copie seule : le NAS n'est jamais modifie (les originaux restent dans le dossier du NAS).

Pas de `net use` : le partage est ouvert avec la session Windows d'Antoine (voir memoire feedback_nas_net_use).

Usage : python sync_dext_pc.py [--simulation]
"""
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

NAS_DIR = Path(r"\\192.168.1.118\Documents GMAO Perso\_En_cours\A mettre dans Dext")
PC_DIR = Path(r"C:\Users\JOSSE\OneDrive\Bureau\A mettre dans Dext")
BOITES = ("Savadur", "Perso")          # sous-dossiers par boite mail (voir DOSSIERS_BOITES dans import_mailbox.py)
MARQUEUR = "[GMAO OK] "
SEEN_PATH = PC_DIR / ".dext_deja_copies.json"
SIMULATION = "--simulation" in sys.argv


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [sync-dext-pc] {msg}", flush=True)


def load_seen() -> set:
    try:
        return set(json.loads(SEEN_PATH.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return set()


def save_seen(seen: set):
    SEEN_PATH.write_text(json.dumps(sorted(seen), ensure_ascii=False, indent=0), encoding="utf-8")


def main() -> int:
    if not NAS_DIR.is_dir():
        log(f"NAS injoignable ({NAS_DIR}) - rien a faire (PC hors reseau ?)")
        return 0
    PC_DIR.mkdir(parents=True, exist_ok=True)
    seen = load_seen()
    copies = 0
    for boite in BOITES:
        src_dir = NAS_DIR / boite
        if not src_dir.is_dir():
            continue
        dest_dir = PC_DIR / boite
        for p in sorted(src_dir.iterdir()):
            if not p.is_file() or not p.name.startswith(MARQUEUR):
                continue
            key = f"{boite}/{p.name}"
            if key in seen:
                continue
            dest = dest_dir / p.name
            log(f"copie : {key}")
            if SIMULATION:
                continue
            try:
                dest_dir.mkdir(parents=True, exist_ok=True)
                if not dest.exists():
                    shutil.copy2(p, dest)
                seen.add(key)
                copies += 1
            except OSError as e:
                log(f"  ERREUR copie {p.name} : {e}")
    if not SIMULATION:
        save_seen(seen)
    log(f"{copies} fichier(s) copie(s) sur le Bureau")
    return 0


if __name__ == "__main__":
    sys.exit(main())
