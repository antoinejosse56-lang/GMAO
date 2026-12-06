"""
A executer UNE FOIS PAR COMPTE (Antoine, puis Pauline) pour autoriser GMAO Pro a gerer une liste
Google Tasks "GMAO Pro" dans ce compte : les BT de gamme y apparaissent comme des taches a cocher
(visibles dans l'appli Google Agenda / Google Tasks) ; cocher une tache valide le BT dans GMAO Pro
(voir sync_gamme_calendar.py).

    python google_tasks_auth.py antoinejosse56@gmail.com
    python google_tasks_auth.py pmuseux@gmail.com      (se connecter avec le compte de Pauline)

Ouvre le navigateur sur l'ecran de consentement Google, recupere le code via un petit serveur local,
verifie l'adresse du compte autorise, et ECRIT le refresh token dans .env sous
GOOGLE_TASKS_REFRESH_TOKEN_<NOM> (le jeton n'est jamais affiche).

Prerequis : GOOGLE_CALENDAR_CLIENT_ID / GOOGLE_CALENDAR_CLIENT_SECRET dans .env (client OAuth
"Application de bureau"), l'API "Google Tasks" activee dans le projet Google Cloud, et le compte
ajoute comme "utilisateur de test" si l'ecran de consentement est en mode test.
"""
import os
import re
import sys
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests
from dotenv import load_dotenv

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(HERE, ".env")
load_dotenv(ENV_PATH)
CLIENT_ID = os.environ["GOOGLE_CALENDAR_CLIENT_ID"]
CLIENT_SECRET = os.environ["GOOGLE_CALENDAR_CLIENT_SECRET"]
PORT = 8734
REDIRECT_URI = f"http://localhost:{PORT}/callback"
SCOPE = "https://www.googleapis.com/auth/tasks https://www.googleapis.com/auth/userinfo.email"
# adresse du compte -> nom de la variable .env
CLES = {
    "antoinejosse56@gmail.com": "GOOGLE_TASKS_REFRESH_TOKEN_ANTOINE",
    "pmuseux@gmail.com": "GOOGLE_TASKS_REFRESH_TOKEN_PAULINE",
}

auth_code = {}


class CallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        if "code" in params:
            auth_code["value"] = params["code"][0]
            self.wfile.write("<html><body><h2>Autorisation recue, vous pouvez fermer cet onglet.</h2></body></html>".encode("utf-8"))
        else:
            auth_code["value"] = None
            auth_code["error"] = str(params.get("error"))
            self.wfile.write(("<html><body><h2>Erreur : " + str(params.get("error")) + "</h2></body></html>").encode("utf-8"))

    def log_message(self, format, *args):
        pass


def write_env(key, value):
    text = open(ENV_PATH, encoding="utf-8").read() if os.path.exists(ENV_PATH) else ""
    line = f"{key}={value}"
    if re.search(rf"^{re.escape(key)}=.*$", text, re.M):
        text = re.sub(rf"^{re.escape(key)}=.*$", lambda m: line, text, flags=re.M)
    else:
        text = text.rstrip("\r\n") + "\n" + line + "\n"
    open(ENV_PATH, "w", encoding="utf-8", newline="").write(text)


def main():
    hint = sys.argv[1].strip().lower() if len(sys.argv) > 1 else ""
    params = {
        "client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI, "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent",
    }
    if hint:
        params["login_hint"] = hint
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)
    print(f"Ouverture du navigateur pour autoriser {hint or 'le compte Google'} ...")
    print("Si rien ne s'ouvre, copiez cette URL dans votre navigateur :")
    print(url, flush=True)
    webbrowser.open(url)
    server = HTTPServer(("localhost", PORT), CallbackHandler)
    print(f"En attente de l'autorisation sur {REDIRECT_URI} ...", flush=True)
    while "value" not in auth_code:
        server.handle_request()
    if not auth_code.get("value"):
        print("Autorisation refusee ou erreur :", auth_code.get("error"))
        return 1
    resp = requests.post("https://oauth2.googleapis.com/token", data={
        "code": auth_code["value"], "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
        "redirect_uri": REDIRECT_URI, "grant_type": "authorization_code"}, timeout=30)
    resp.raise_for_status()
    tokens = resp.json()
    refresh = tokens.get("refresh_token")
    if not refresh:
        print("Pas de refresh_token retourne : revoquez l'acces sur https://myaccount.google.com/permissions puis relancez.")
        return 1
    who = requests.get("https://www.googleapis.com/oauth2/v3/userinfo",
                       headers={"Authorization": "Bearer " + tokens["access_token"]}, timeout=30).json()
    email = (who.get("email") or "").lower()
    key = CLES.get(email)
    if not key:
        print(f"Compte inattendu : {email or '?'} (attendu : {', '.join(CLES)}). Rien n'a ete enregistre.")
        return 1
    write_env(key, refresh)
    print(f"OK : compte {email} autorise, jeton enregistre dans .env sous {key}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
