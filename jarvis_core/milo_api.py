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
    # Chat du projet, comme Claude : Maxence écrit la modification à gauche,
    # Milo répartit les tâches et le résultat final se met à jour à droite.
    m = re.match(r"^/api/milo/projects/([\w-]+)/chat$", path)
    if m and method == "POST":
        b = body() or {}
        try:
            milo.chat_message(m.group(1), str(b.get("text") or ""))
        except ValueError as e:
            raise Bad(400, str(e)) from None
        return milo.project_detail(m.group(1), sign=sign)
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
    # Pages IA semi-automatiques : liste, ajout (nom + adresse https seulement,
    # jamais de mot de passe), préparation d'envoi, résultat rapporté par
    # Maxence. Aucune route ne lit un compte ni n'envoie quoi que ce soit.
    if path == "/api/milo/ai-pages" and method == "GET":
        return milo.ai_pages()
    if path == "/api/milo/ai-pages" and method == "POST":
        b = body()
        try:
            return milo.add_ai_page(str(b.get("label") or ""), str(b.get("url") or ""))
        except ValueError as e:
            raise Bad(400, str(e)) from None
    # Comptes par IA (1.9.6) : principal + secondaire…, chacun relié à un
    # profil Edge. Choix manuel de Maxence, aucune bascule automatique.
    if path == "/api/milo/ai-accounts" and method == "POST":
        b = body() or {}
        try:
            return milo.add_ai_account(str(b.get("provider") or ""),
                                       str(b.get("label") or ""),
                                       str(b.get("profile_id") or ""))
        except ValueError as e:
            raise Bad(400, str(e)) from None
    m = re.match(r"^/api/milo/ai-accounts/([\w-]+)$", path)
    if m and method in ("POST", "DELETE"):
        b = body() or {}
        try:
            if method == "DELETE":
                return milo.delete_ai_account(m.group(1))
            return milo.update_ai_account(
                m.group(1),
                label=(str(b["label"]) if "label" in b else None),
                profile_id=(str(b["profile_id"]) if "profile_id" in b else None))
        except ValueError as e:
            raise Bad(400, str(e)) from None
    # Connecteur Edge (1.9.4) : état + jeton d'appairage (affichage unique).
    if path == "/api/milo/edge/status" and method == "GET":
        return milo.edge_status()
    if path == "/api/milo/edge/token" and method == "POST":
        b = body() or {}
        if milo.edge_token() and not b.get("regenerate"):
            raise Bad(409, "Un jeton d'appairage Edge existe déjà : il ne peut pas être "
                           "réaffiché. Régénérez-en un nouveau si besoin (l'ancien "
                           "cessera de fonctionner, recollez le nouveau dans l'extension).")
        token = milo.edge_token(create=True, regenerate=bool(b.get("regenerate")))
        return {"token": token, "has_token": True, "edge": milo.edge_status()}
    if path == "/api/milo/import" and method == "POST":
        b = body()
        try:
            project = milo.import_project(
                title=str(b.get("title") or ""), content=str(b.get("content") or ""),
                filename=str(b.get("filename") or ""), data_url=str(b.get("data_url") or ""),
                github_url=str(b.get("github_url") or ""))
        except ValueError as e:
            raise Bad(400, str(e)) from None
        if b.get("launch"):
            milo.run_async(project["id"])
        return milo.project_detail(project["id"], sign=sign)
    m = re.match(r"^/api/milo/projects/([\w-]+)/repair-final$", path)
    if m and method == "POST":
        try:
            project = milo.repair_final(m.group(1))
        except ValueError as e:
            raise Bad(400, str(e)) from None
        if any(t.get("channel") != "page" and t["status"] == "à faire"
               for t in project["tasks"]):
            milo.run_async(m.group(1))
        return milo.project_detail(m.group(1), sign=sign)
    m = re.match(r"^/api/milo/projects/([\w-]+)/tasks/([\w-]+)/(channel|prepare|sent|fetch|result|edge-send|edge-fetch|delete-result)$", path)
    if m and method == "POST":
        pid, task_id, action = m.groups()
        b = body() or {}
        try:
            if action == "channel":
                milo.set_task_channel(pid, task_id, str(b.get("channel") or ""),
                                      str(b.get("provider") or ""))
            elif action == "prepare":
                return milo.prepare_task(pid, task_id)
            elif action == "fetch":
                return milo.prepare_task(pid, task_id, fetch=True)
            elif action == "edge-send":
                return milo.edge_send_task(pid, task_id, str(b.get("account_id") or ""))
            elif action == "edge-fetch":
                out = milo.edge_fetch_task(pid, task_id, str(b.get("account_id") or ""))
                project = out["project"]
                done = {t["id"] for t in project["tasks"] if t["status"].startswith("terminée")}
                if any(t.get("channel") != "page" and t["status"] in ("à faire", "échec")
                       and all(d in done for d in t["depends_on"]) for t in project["tasks"]):
                    milo.run_async(pid)
                detail = milo.project_detail(pid, sign=sign)
                detail["edge_message"] = out["message"]
                return detail
            elif action == "delete-result":
                milo.delete_task_result(pid, task_id)
            elif action == "sent":
                milo.mark_task_sent(pid, task_id)
            elif action == "result":
                milo.submit_task_result(pid, task_id, str(b.get("result") or ""),
                                        str(b.get("filename") or ""), str(b.get("data_url") or ""))
                # Les tâches API qui attendaient ce morceau repartent toutes seules ;
                # les tâches page IA, elles, attendent toujours Maxence.
                project = milo.get(pid)
                done = {t["id"] for t in project["tasks"] if t["status"].startswith("terminée")}
                if any(t.get("channel") != "page" and t["status"] in ("à faire", "échec")
                       and all(d in done for d in t["depends_on"]) for t in project["tasks"]):
                    milo.run_async(pid)
        except ValueError as e:
            raise Bad(400, str(e)) from None
        return milo.project_detail(pid, sign=sign)
    # Agents planifiés : création, pause, suppression, exécution. Une action
    # irréversible (packs) exige confirm=true + l'identifiant de la
    # demande de confirmation précise créée pour cet agent,
    # et même alors Milo ouvre seulement la page : Maxence clique lui-même.
    if path == "/api/milo/agents" and method == "GET":
        return milo.agents_view()
    if path == "/api/milo/agents" and method == "POST":
        b = body()
        try:
            milo.create_agent(str(b.get("name") or ""), b.get("schedule") or {}, b.get("action") or {})
        except ValueError as e:
            raise Bad(400, str(e)) from None
        return milo.agents_view()
    m = re.match(r"^/api/milo/agents/([\w-]+)/(pause|resume|delete|run)$", path)
    if m and method == "POST":
        agent_id, action = m.groups()
        b = body() or {}
        try:
            if action == "pause":
                milo.set_agent_enabled(agent_id, False)
            elif action == "resume":
                milo.set_agent_enabled(agent_id, True)
            elif action == "delete":
                milo.delete_agent(agent_id)
            elif action == "run":
                return milo.run_agent(agent_id, confirm=bool(b.get("confirm")),
                                      confirmation_id=str(b.get("confirmation_id") or ""))
        except ValueError as e:
            raise Bad(400, str(e)) from None
        return milo.agents_view()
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


def handle_edge(app, method, path, q, body, presented_token):
    """Pont de l'extension Edge : routes /api/edge/*, jeton d'appairage requis.

    Appelées uniquement par l'extension installée dans l'Edge de Maxence,
    sur 127.0.0.1 (garde d'hôte/origine dans server.py). Aucune commande
    n'existe sans un clic explicite dans Milo ; l'extension ne fait que
    remplir un prompt ou lire la dernière réponse visible, sur demande.
    """
    milo = app.milo
    if not milo.check_edge_token(presented_token):
        raise Bad(401, "Jeton d'appairage Edge invalide ou absent : recollez le jeton "
                       "affiché dans Milo (Pages IA) dans l'extension.")
    if path == "/api/edge/poll" and method == "GET":
        try:
            wait = float((q.get("wait") or ["20"])[0])
        except (TypeError, ValueError):
            wait = 20
        command = milo.edge_poll(wait, str((q.get("profile") or [""])[0]),
                                 str((q.get("label") or [""])[0]))
        return {"ok": True, "app": "milo", "command": command}
    if path == "/api/edge/result" and method == "POST":
        b = body() or {}
        if not b.get("command_id"):
            raise Bad(400, "command_id manquant.")
        return milo.edge_result(str(b["command_id"]), b)
    raise Bad(404, "Route Edge inconnue.")
