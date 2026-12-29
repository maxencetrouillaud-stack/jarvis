"""Routes HTTP locales du mode chef de projet Milo (panneau « Projet Milo »).

Ces routes passent par le garde local habituel de server.py (127.0.0.1 + jeton de
session). L'accès distant de Muse passe par l'API séparée de milo.py, avec son
propre jeton, et n'est jamais exposé par ces routes.
"""
import re
from urllib.parse import unquote


class Bad(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def handle(app, method, path, q, body):
    """Renvoie un objet JSON, ou None si la route n'existe pas. `body` est une fonction."""
    milo = app.milo
    sign = getattr(getattr(app, "ws", None), "sign", None)
    if path == "/api/milo/plan" and method == "POST":
        try:
            return milo.plan(str(body().get("idea") or ""))
        except ValueError as e:
            raise Bad(400, str(e)) from None
    if path == "/api/milo/projects" and method == "GET":
        return milo.list_projects()
    if path == "/api/milo/projects" and method == "POST":
        b = body()
        try:
            project = milo.create(str(b.get("idea") or ""),
                                  approve_expensive=bool(b.get("approve_expensive")))
        except ValueError as e:
            raise Bad(400, str(e)) from None
        if b.get("launch", True):
            milo.run_async(project["id"])
        return milo.project_detail(project["id"], sign=sign)
    # Vue globale, lecture seule : aperçu d'un fichier regroupé dans le projet
    # (réponse d'une IA, image Gemini, artefact…). Le chemin est protégé côté
    # moteur : impossible de sortir du dossier du projet.
    m = re.match(r"^/api/milo/projects/([\w-]+)/files/(.+)$", path)
    if m and method == "GET":
        try:
            return milo.project_file(m.group(1), unquote(m.group(2)), sign=sign)
        except ValueError as e:
            raise Bad(404, str(e)) from None
    m = re.match(r"^/api/milo/projects/([\w-]+)(/run)?$", path)
    if m:
        if m.group(2) and method == "POST":
            project = milo.get(m.group(1))
            if not project:
                raise Bad(404, "Projet Milo introuvable.")
            b = body()
            milo.run_async(project["id"], approve_expensive=b.get("approve_expensive"))
            return milo.project_detail(project["id"], sign=sign)
        if method == "GET":
            detail = milo.project_detail(m.group(1), sign=sign)
            if not detail:
                raise Bad(404, "Projet Milo introuvable.")
            return detail
    if path == "/api/milo/learning" and method == "GET":
        return milo.learning()
    if path == "/api/milo/strengths" and method == "GET":
        return milo.strengths_view()
    if path == "/api/milo/learning/reset" and method == "POST":
        return milo.reset_learning()
    m = re.match(r"^/api/milo/projects/([\w-]+)/feedback$", path)
    if m and method == "POST":
        b = body()
        try:
            milo.feedback(m.group(1), str(b.get("task_id") or ""), str(b.get("rating") or ""))
            return milo.project_detail(m.group(1), sign=sign)
        except ValueError as e:
            raise Bad(400, str(e)) from None
    if path == "/api/milo/remote" and method == "GET":
        return {"enabled": bool(app.settings.get("milo_remote_enabled")),
                "bind": app.settings.get("milo_remote_bind"),
                "port": app.settings.get("milo_remote_port"),
                "has_token": bool(milo.remote_token()),
                "running": app.remote_httpd is not None}
    if path == "/api/milo/remote/token" and method == "POST":
        # Affichage unique : le jeton n'est renvoyé qu'au moment de sa génération
        # (première fois, ou régénération explicitement confirmée). Ensuite, seul
        # « jeton présent » est visible ; jamais de réaffichage, jamais de log.
        b = body() or {}
        if milo.remote_token() and not b.get("regenerate"):
            raise Bad(409, "Un jeton existe déjà : il ne peut pas être réaffiché. "
                           "Régénérez-en un nouveau si besoin (l'ancien cessera de fonctionner).")
        token = (milo.regenerate_remote_token() if b.get("regenerate")
                 else milo.remote_token(create=True))
        return {"token": token, "has_token": True}
    return None
