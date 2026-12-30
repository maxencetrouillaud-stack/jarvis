"""Tests du mode chef de projet Milo : aucun appel réseau, aucune vraie clé."""
import base64
import io
import json
import sys
import zipfile
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jarvis_core.config import Settings
from jarvis_core.keystore import SecretStore
from jarvis_core import milo_api
from jarvis_core.milo import (Milo, assess_difficulty, choose_model, estimate_cost,
                              extract_html_documents, heuristic_plan,
                              model_tier_price, serve_remote)

MODELS = [
    "qwen:qwen-flash", "qwen:qwen-plus", "qwen:qwen-max",
    "openai:gpt-5-nano", "openai:gpt-4.1", "openai:gpt-5",
    "gemini:gemini-flash-lite", "gemini:gemini-flash", "gemini:gemini-pro",
    "anthropic:claude-haiku", "anthropic:claude-sonnet", "anthropic:claude-opus",
    "ollama:qwen3:4b",
]


class FakeBrain:
    def __init__(self, models=MODELS):
        self.models = list(models)
        self.calls = []

    def available(self):
        return list(self.models)

    def complete(self, ref, system, messages, max_tokens=1200, temperature=0.2):
        self.calls.append(ref)
        if ref.startswith("ollama:"):
            return json.dumps([
                {"type": "code", "title": "Code", "brief": "Écris le code demandé, complet.", "depends_on": []},
                {"type": "review", "title": "Revue", "brief": "Relis le code et corrige les erreurs.", "depends_on": [1]},
            ])
        return "Résultat complet et détaillé de la tâche, avec tout ce qu'il faut pour l'utiliser."



def complete_dependencies(milo, pid, keep_id):
    """Marque terminées les tâches dont keep_id dépend (récursivement),
    comme après un vrai run : une tâche Edge n'est envoyable qu'après."""
    project = milo.get(pid)
    by_id = {t["id"]: t for t in project["tasks"]}
    seen = set()
    def visit(tid):
        for dep in by_id.get(tid, {}).get("depends_on") or []:
            if dep in seen or dep not in by_id:
                continue
            seen.add(dep)
            visit(dep)
            by_id[dep]["status"] = "terminée"
            by_id[dep]["result"] = by_id[dep].get("result") or "Résultat de la tâche précédente, complet."
    visit(keep_id)
    milo._save(project)
    return project

class MiloTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = Settings(home / "settings.json")
        self.settings.update({"milo_free_mode": False})  # tests historiques : routage complet
        self.keys = SecretStore(home / "keys.json")
        self.brain = FakeBrain()
        self.milo = Milo(self.settings, self.keys, self.brain, home)

    def tearDown(self):
        self.tmp.cleanup()

    def test_heuristic_plan_types(self):
        tasks = heuristic_plan("Crée une application de suivi avec une belle interface, un logo et une documentation")
        types = [t["type"] for t in tasks]
        self.assertIn("code", types)
        self.assertIn("design", types)
        self.assertEqual(types[-1], "review")
        self.assertEqual(set(tasks[-1]["depends_on"]), {t["id"] for t in tasks[:-1]})

    def test_difficulty_and_tiers(self):
        self.assertEqual(assess_difficulty("Résume ce petit texte"), "facile")
        self.assertEqual(assess_difficulty("Refonte architecture complexe " + "x" * 800, "architecture"), "difficile")
        self.assertEqual(model_tier_price("anthropic", "claude-opus-4")[0], 3)
        self.assertEqual(model_tier_price("qwen", "qwen-flash")[0], 1)
        self.assertEqual(estimate_cost("ollama", "qwen3:4b", "difficile"), 0.0)

    def test_choose_cheapest_capable(self):
        models = ["claude-haiku", "claude-sonnet", "claude-opus"]
        self.assertEqual(choose_model("anthropic", models, "facile")[0], "claude-haiku")
        self.assertEqual(choose_model("anthropic", models, "difficile")[0], "claude-opus")
        # escalade forcée au niveau 3 même pour une tâche facile
        self.assertEqual(choose_model("anthropic", models, "facile", min_tier=3)[0], "claude-opus")

    def test_plan_local_no_external_token(self):
        plan = self.milo.plan("Crée une application de suivi de chantier")
        self.assertIn("local", plan["planner"])
        code = [t for t in plan["tasks"] if t["type"] == "code"][0]
        self.assertEqual(code["provider"], "qwen")  # code en volume -> Qwen
        self.assertGreater(plan["estimate_usd"], 0)

    def test_plan_fallback_rules(self):
        self.brain.models = [m for m in MODELS if not m.startswith("ollama:")]
        plan = self.milo.plan("Crée un site avec un logo")
        self.assertIn("règles locales", plan["planner"])
        self.assertTrue(plan["tasks"])

    def test_run_end_to_end_and_resume(self):
        project = self.milo.create("Crée une application de suivi")
        done = self.milo.run(project["id"])
        self.assertEqual(done["status"], "terminé")
        self.assertTrue(all(t["status"].startswith("terminée") for t in done["tasks"]))
        self.assertGreater(done["spent_usd"], 0)
        ws = self.milo.dir / project["id"]
        self.assertTrue((ws / "resume.md").is_file())
        calls = len(self.brain.calls)
        again = self.milo.run(project["id"])  # reprise : rien n'est refait
        self.assertEqual(again["status"], "terminé")
        self.assertEqual(len(self.brain.calls), calls)

    def test_escalation_on_poor_result(self):
        self.brain.models = [m for m in MODELS if not m.startswith("ollama:")]
        project = self.milo.create("Écris le code d'un petit script")
        seen = []

        def flaky(ref, system, messages, max_tokens=4096):
            seen.append(ref)
            if not any(x in ref for x in ("max", "opus", "gpt-5", "pro")) or "nano" in ref:
                return "ok"  # trop court : le contrôle local doit escalader
            return "Résultat complet et détaillé, prêt à utiliser tel quel."

        done = self.milo.run(project["id"], complete=flaky)
        escalated = [t for t in done["tasks"] if len(t["attempts"]) > 1]
        self.assertTrue(escalated, f"aucune escalade, appels : {seen}")

    def test_budget_cap_stops(self):
        self.settings.update({"milo_budget_project_usd": 0.000001})
        project = self.milo.create("Crée une application complète et complexe " + "détails " * 100)
        done = self.milo.run(project["id"])
        self.assertIn(done["status"], ("arrêté (budget)", "partiel"))
        self.assertTrue(any(t["status"].startswith("arrêtée") for t in done["tasks"]))

    def test_approval_threshold(self):
        self.settings.update({"milo_approval_threshold_usd": 0.000001,
                              "milo_budget_project_usd": 100.0})
        project = self.milo.create("Crée une application de suivi")
        done = self.milo.run(project["id"])
        self.assertEqual(done["status"], "en attente de validation")
        done = self.milo.run(project["id"], approve_expensive=True)
        self.assertEqual(done["status"], "terminé")

    def test_remote_orders_auth(self):
        token = self.milo.remote_token(create=True)
        self.assertTrue(token)
        httpd = serve_remote(self.milo, "127.0.0.1", 0)
        port = httpd.server_address[1]
        try:
            def call(method, path, body=None, auth=None):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}", method=method,
                    data=json.dumps(body).encode() if body is not None else None,
                    headers={"Content-Type": "application/json",
                             **({"Authorization": f"Bearer {auth}"} if auth else {})})
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return r.status, json.loads(r.read())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read())

            self.assertEqual(call("GET", "/milo/health")[0], 200)
            self.assertEqual(call("POST", "/milo/orders", {"idea": "Crée une app"})[0], 401)
            self.assertEqual(call("POST", "/milo/orders", {"idea": "Crée une app"}, auth="faux")[0], 401)
            code, order = call("POST", "/milo/orders", {"idea": "Crée une application de suivi"}, auth=token)
            self.assertEqual(code, 201)
            code, status = call("GET", f"/milo/orders/{order['order_id']}", auth=token)
            self.assertEqual(code, 200)
            self.assertIn("tasks", status)
        finally:
            httpd.shutdown()

    def test_remote_settings_section_state_and_one_time_token(self):
        # Fausse app minimale : mêmes attributs que server.App pour ces routes.
        class FakeApp:
            pass
        app = FakeApp()
        app.milo, app.settings, app.remote_httpd = self.milo, self.settings, None
        # État initial : désactivé, 127.0.0.1:8766, pas de jeton, pas démarré.
        st = milo_api.handle(app, "GET", "/api/milo/remote", {}, lambda: {})
        self.assertEqual(st, {"enabled": False, "bind": "127.0.0.1", "port": 8766,
                              "has_token": False, "running": False})
        # Activation via le réglage (interrupteur de l'interface).
        self.settings.update({"milo_remote_enabled": True})
        st = milo_api.handle(app, "GET", "/api/milo/remote", {}, lambda: {})
        self.assertTrue(st["enabled"])
        self.assertFalse(st["running"])  # redémarrage nécessaire
        # Génération : jeton renvoyé une seule fois.
        r = milo_api.handle(app, "POST", "/api/milo/remote/token", {}, lambda: {})
        token = r["token"]
        self.assertTrue(token and r["has_token"])
        self.assertTrue(self.milo.check_remote_token(token))
        # Non-réaffichage : un second appel sans régénération est refusé,
        # et l'état ne contient jamais le jeton.
        with self.assertRaises(milo_api.Bad) as cm:
            milo_api.handle(app, "POST", "/api/milo/remote/token", {}, lambda: {})
        self.assertEqual(cm.exception.code, 409)
        st = milo_api.handle(app, "GET", "/api/milo/remote", {}, lambda: {})
        self.assertTrue(st["has_token"])
        self.assertNotIn(token, json.dumps(st))
        # Régénération explicite : nouveau jeton, l'ancien ne marche plus.
        r2 = milo_api.handle(app, "POST", "/api/milo/remote/token", {},
                             lambda: {"regenerate": True})
        self.assertNotEqual(r2["token"], token)
        self.assertFalse(self.milo.check_remote_token(token))
        self.assertTrue(self.milo.check_remote_token(r2["token"]))

    def test_remote_refuses_public_bind(self):
        with self.assertRaises(ValueError):
            serve_remote(self.milo, "0.0.0.0", 0)


class MiloProjectsViewTest(MiloTest):
    """Vue globale : liste, détail regroupé, fichiers protégés, projets sur disque."""

    def test_list_and_detail_group_everything(self):
        project = self.milo.create("Crée une application de suivi")
        self.milo.run(project["id"])
        ws = self.milo.dir / project["id"]
        (ws / "visuel.png").write_bytes(b"\x89PNG\r\n\x1a\nfaux")
        (ws / "artefact.html").write_text("<h1>Bonjour</h1>", encoding="utf-8")
        listed = self.milo.list_projects()
        self.assertEqual([p["id"] for p in listed], [project["id"]])
        self.assertEqual(listed[0]["progress"]["percent"], 100)
        self.assertGreater(listed[0]["spent_usd"], 0)
        detail = self.milo.project_detail(project["id"])
        self.assertIn("Crée une application de suivi", detail["resume"])
        self.assertTrue(all(t["result"] for t in detail["tasks"]))
        kinds = {f["path"]: f["kind"] for f in detail["files"]}
        self.assertEqual(kinds["resume.md"], "texte")
        self.assertEqual(kinds["visuel.png"], "image")
        self.assertEqual(kinds["artefact.html"], "site")
        img = self.milo.project_file(project["id"], "visuel.png")
        self.assertTrue(img["data_url"].startswith("data:image/png;base64,"))
        txt = self.milo.project_file(project["id"], "artefact.html")
        self.assertIn("Bonjour", txt["content"])

    def test_file_paths_cannot_escape_project(self):
        project = self.milo.create("Crée une application de suivi")
        secret = self.milo.dir / "secret.txt"
        secret.write_text("ne doit pas fuiter", encoding="utf-8")
        for bad in ("../secret.txt", "..\\secret.txt", "/etc/passwd", "", "resume.md/../../secret.txt"):
            with self.assertRaises(ValueError, msg=bad):
                self.milo.project_file(project["id"], bad)
        with self.assertRaises(ValueError):
            self.milo.project_file("../ailleurs", "resume.md")
        self.assertIsNone(self.milo.project_detail("../../etc"))
        self.assertIsNone(self.milo.get("../secret"))

    def test_empty_and_disk_only_projects(self):
        self.assertEqual(self.milo.list_projects(), [])
        project = self.milo.create("Idée toute simple")  # planifié, rien d'exécuté
        detail = self.milo.project_detail(project["id"])
        self.assertEqual(detail["progress"]["done"], 0)
        self.assertTrue(detail["resume"])
        # Ancien projet présent seulement sur le disque : visible sans migration.
        ws = self.milo.dir / "ancien-projet"
        ws.mkdir()
        (ws / "resume.md").write_text("# Mon ancien projet\n\nÉtat : terminé\n", encoding="utf-8")
        (ws / "t1-code.md").write_text("# Code\n\nRésultat gardé.\n", encoding="utf-8")
        listed = {p["id"]: p for p in self.milo.list_projects()}
        self.assertEqual(listed["ancien-projet"]["idea"], "Mon ancien projet")
        detail = self.milo.project_detail("ancien-projet")
        self.assertEqual(detail["tasks"], [])
        self.assertIn("Mon ancien projet", detail["resume"])
        self.assertEqual({f["path"] for f in detail["files"]}, {"resume.md", "t1-code.md"})

    def test_api_routes_read_only(self):
        from jarvis_core import milo_api

        class App:
            pass
        app = App()
        app.milo = self.milo
        project = self.milo.create("Crée une application de suivi")
        self.milo.run(project["id"])
        listed = milo_api.handle(app, "GET", "/api/milo/projects", {}, lambda: {})
        self.assertEqual(listed[0]["progress"]["percent"], 100)
        detail = milo_api.handle(app, "GET", f"/api/milo/projects/{project['id']}", {}, lambda: {})
        self.assertTrue(detail["files"] and detail["resume"])
        f = milo_api.handle(app, "GET", f"/api/milo/projects/{project['id']}/files/resume.md", {}, lambda: {})
        self.assertIn("Crée une application", f["content"])
        with self.assertRaises(milo_api.Bad):
            milo_api.handle(app, "GET", f"/api/milo/projects/{project['id']}/files/..%2Fjournal.jsonl", {}, lambda: {})


COMPTEUR = ("<!DOCTYPE html>\n<html lang=\"fr\"><head><meta charset=\"utf-8\">"
            "<title>Compteur</title></head><body><p id=\"n\">0</p>"
            "<button onclick=\"document.getElementById('n').textContent++\">+1</button>"
            "</body></html>")


class MiloHtmlPreviewTest(MiloTest):
    """Aperçu vivant : détection des sites, fichier index.html, sandbox UI."""

    def test_extract_html_documents(self):
        fenced = f"Voici ton site :\n\n```html\n{COMPTEUR}\n```\n\nClique sur +1 !"
        self.assertEqual(extract_html_documents(fenced), [COMPTEUR])
        self.assertEqual(extract_html_documents(COMPTEUR), [COMPTEUR])
        self.assertEqual(extract_html_documents("```html\n<h1>fragment</h1>\n```"), [])
        self.assertEqual(extract_html_documents("Aucun site ici, juste du texte."), [])
        self.assertEqual(extract_html_documents(fenced + "\n" + fenced), [COMPTEUR])

    def test_site_saved_as_index_html_without_overwriting(self):
        project = self.milo.create("Un compteur de clics")
        project["tasks"][0]["result"] = f"```html\n{COMPTEUR}\n```"
        project["tasks"][0]["status"] = "terminée"
        self.milo._save(project)
        ws = self.milo.dir / project["id"]
        self.assertEqual((ws / "index.html").read_text(encoding="utf-8"), COMPTEUR)
        detail = self.milo.project_detail(project["id"])
        self.assertEqual(len(detail["html_previews"]), 1)
        self.assertEqual(detail["html_previews"][0]["name"], "index.html")
        self.assertIn("+1", detail["html_previews"][0]["content"])
        # Un index.html différent déjà présent n'est jamais écrasé en silence.
        (ws / "index.html").write_text("<html><body>à moi</body></html>", encoding="utf-8")
        self.milo._save(project)
        self.assertIn("à moi", (ws / "index.html").read_text(encoding="utf-8"))
        self.assertEqual((ws / "index-2.html").read_text(encoding="utf-8"), COMPTEUR)
        self.milo._save(project)  # sauvegarde répétée : pas de prolifération
        self.assertFalse((ws / "index-3.html").exists())

    def test_old_project_preview_from_task_result(self):
        # Projet terminé avant l'enregistrement automatique : le site est
        # retrouvé dans la réponse de l'IA, sans fichier .html sur le disque.
        project = self.milo.create("Un compteur de clics")
        ws = self.milo.dir / project["id"]
        for f in ws.glob("*.html"):
            f.unlink()
        project["tasks"][0]["result"] = f"```html\n{COMPTEUR}\n```"
        # Écriture directe du JSON, sans passer par _save (ancien format).
        (self.milo.dir / f"{project['id']}.json").write_text(
            json.dumps(project, ensure_ascii=False), encoding="utf-8")
        detail = self.milo.project_detail(project["id"])
        self.assertEqual(len(detail["html_previews"]), 1)
        self.assertIn("Compteur", detail["html_previews"][0]["content"])

    def test_ui_iframe_sandboxed_no_token_access(self):
        root = Path(__file__).resolve().parent.parent
        for rel in ("ui/milo.tsx", "web/app.js"):
            src = (root / rel).read_text(encoding="utf-8", errors="replace")
            self.assertIn("allow-scripts", src, rel)
            # Jamais d'accès à l'origine de Milo depuis le site généré.
            self.assertNotRegex(src, r"sandbox[=:]\"[^\"]*allow-same-origin")
        ui = (root / "ui/milo.tsx").read_text(encoding="utf-8")
        self.assertIn('sandbox="allow-scripts"', ui)
        # Jamais de srcdoc : il hérite de la CSP stricte de la page Milo
        # (script-src 'self') et bloque les scripts inline du site.
        self.assertNotIn("srcDoc", ui)
        self.assertIn("src={site.url}", ui)
        # Panneau latéral droit façon Claude : un site, onglets Aperçu/Code.
        self.assertIn("milo-side", ui)
        self.assertIn(">Code<", ui)
        # Le HTML généré ne reçoit ni le jeton de session ni l'accès à l'API Milo.
        self.assertNotIn("X-Milo-Token", ui.split("SitePanel")[1].split("Projet Milo")[0])

    def test_counter_site_served_with_inline_scripts_allowed(self):
        # Régression 0.8.5 : le compteur s'affichait mais +1 ne faisait rien,
        # car le srcdoc héritait de la CSP de la page Milo. Le site doit être
        # servi par /sandbox/milo/… avec script-src 'unsafe-inline'.
        from jarvis_core.server import App, serve
        app = App(Path(self.tmp.name), {})
        try:
            project = app.milo.create("Un compteur de clics")
            project["tasks"][0]["result"] = f"```html\n{COMPTEUR}\n```"
            project["tasks"][0]["status"] = "terminée"
            app.milo._save(project)
            httpd = serve(app, 0)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            op = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            def call(path, headers=None):
                req = urllib.request.Request(base + path, headers=headers or {})
                try:
                    with op.open(req, timeout=20) as r:
                        return r.status, r.headers, r.read()
                except urllib.error.HTTPError as e:
                    return e.code, e.headers, e.read()

            # La page Milo garde sa CSP stricte (pas d'inline pour elle-même).
            st, hd, _ = call("/")
            self.assertEqual(st, 200)
            self.assertNotIn("script-src 'unsafe-inline'", hd["Content-Security-Policy"])
            # Le détail du projet donne une adresse signée pour le site.
            st, _, raw = call(f"/api/milo/projects/{project['id']}",
                              {"X-Milo-Token": app.token})
            self.assertEqual(st, 200)
            url = json.loads(raw)["html_previews"][0]["url"]
            self.assertTrue(url.startswith("/sandbox/milo/"))
            # Le site servi peut exécuter ses scripts inline (bouton +1),
            # sans réseau ni accès à l'origine de Milo.
            st, hd, body = call(url)
            self.assertEqual(st, 200)
            csp = hd["Content-Security-Policy"]
            self.assertIn("script-src 'unsafe-inline'", csp)
            self.assertIn("sandbox allow-scripts", csp)
            self.assertIn("connect-src 'none'", csp)
            self.assertNotIn("allow-same-origin", csp)
            self.assertIn(b"+1", body)
            self.assertEqual(call(url.replace("s=", "s=x"))[0], 403)
            httpd.shutdown()
            httpd.server_close()
        finally:
            app.close()


if __name__ == "__main__":
    unittest.main()


class MiloAssemblyTest(MiloTest):
    """Assemblage final : Milo récupère les morceaux des IA et fabrique UN
    résultat unique (resultat/), montré par défaut à droite."""

    def _project_with_pieces(self):
        project = self.milo.create("Un site compteur avec un texte et un visuel")
        by_type = {}
        for t in project["tasks"]:
            by_type.setdefault(t["type"], t)
        code = by_type.get("code") or project["tasks"][0]
        code["type"] = "code"
        code["result"] = f"```html\n{COMPTEUR}\n```"
        code["status"] = "terminée"
        others = [t for t in project["tasks"] if t["id"] != code["id"]]
        texte = others[0]
        texte["type"] = "writing"
        texte["title"] = "Texte de présentation"
        texte["result"] = ("Bienvenue sur le compteur de Maxence.\n\n"
                           "Cliquez sur le bouton pour ajouter un point à chaque fois.")
        texte["status"] = "terminée"
        for t in others[1:]:
            t["status"] = "terminée"
            t["result"] = "Revue : tout est cohérent, aucun point bloquant à signaler ici."
        self.milo._save(project)
        ws = self.milo.dir / project["id"]
        (ws / "visuel.png").write_bytes(b"\x89PNG\r\n\x1a\nfaux-visuel")
        return project

    def test_code_image_text_assembled_into_one_final_shown_first(self):
        project = self._project_with_pieces()
        done = self.milo.run(project["id"])  # tâches déjà terminées : assemblage seul
        self.assertEqual(done["status"], "terminé")
        final = done["final"]
        self.assertEqual(final["status"], "assemblé")
        self.assertEqual(final["kind"], "site")
        self.assertEqual(final["path"], "resultat/index.html")
        self.assertEqual(final["cost_usd"], 0.0)
        ws = self.milo.dir / project["id"]
        page = (ws / "resultat" / "index.html").read_text(encoding="utf-8")
        self.assertIn("+1", page)                       # le code du compteur
        # 1.9.8 « le jeu ne se lance pas » : la page finale est le HTML de
        # la tâche code SEUL et intact, aucun texte/image mélangé dedans.
        self.assertEqual(page.strip(), COMPTEUR.strip())
        self.assertNotIn("Bienvenue sur le compteur", page)
        morceaux = (ws / "resultat" / "morceaux.md").read_text(encoding="utf-8")
        self.assertIn("Bienvenue sur le compteur", morceaux)
        self.assertTrue((ws / "resultat" / "assets" / "visuel.png").is_file())
        self.assertTrue((ws / "resultat" / "LISEZ-MOI.md").is_file())
        # Le panneau de droite montre le résultat final par défaut (en premier),
        # les morceaux restent consultables ensuite.
        detail = self.milo.project_detail(project["id"])
        self.assertTrue(detail["html_previews"][0]["final"])
        self.assertEqual(detail["html_previews"][0]["name"], "resultat/index.html")
        self.assertNotIn("Bienvenue", detail["html_previews"][0]["content"])
        self.assertGreater(len(detail["html_previews"]), 1)
        self.assertIn("Résultat final assemblé", detail["final"]["message"])
        # Reprise : morceaux inchangés, aucun nouvel appel, même résultat.
        calls = len(self.brain.calls)
        again = self.milo.run(project["id"])
        self.assertEqual(len(self.brain.calls), calls)
        self.assertEqual(again["final"]["signature"], final["signature"])

    def test_document_project_assembled(self):
        project = self.milo.create("Un guide de démarrage")
        for t in project["tasks"]:
            t["status"] = "terminée"
            t["result"] = f"Contenu détaillé de la tâche {t['title']}, prêt à lire."
        self.milo._save(project)
        done = self.milo.run(project["id"])
        self.assertEqual(done["final"]["kind"], "document")
        ws = self.milo.dir / project["id"]
        doc = (ws / "resultat" / "resultat.md").read_text(encoding="utf-8")
        for t in project["tasks"]:
            self.assertIn(t["title"], doc)
        detail = self.milo.project_detail(project["id"])
        self.assertTrue(detail["html_previews"][0]["final"])

    def test_assembly_failure_falls_back_to_best_piece(self):
        project = self._project_with_pieces()
        original = Milo._build_final

        def boom(self_, project_, complete=None):
            raise RuntimeError("assemblage cassé exprès")
        Milo._build_final = boom
        try:
            done = self.milo.run(project["id"])
        finally:
            Milo._build_final = original
        self.assertEqual(done["final"]["status"], "repli")
        self.assertIn("assemblage complet a échoué", done["final"]["message"])
        self.assertIn("morceau le plus récent", done["final"]["message"])
        ws = self.milo.dir / project["id"]
        self.assertIn("+1", (ws / "resultat" / "index.html").read_text(encoding="utf-8"))
        # Rien n'est perdu : les morceaux des IA sont toujours là.
        self.assertTrue(all(t["result"] for t in done["tasks"]))
        detail = self.milo.project_detail(project["id"])
        self.assertTrue(detail["html_previews"][0]["final"])

    def test_old_finished_project_assembled_on_open(self):
        # Projet terminé avant l'assemblage (compteur) : à l'ouverture du
        # détail, Milo assemble et le résultat final passe devant.
        project = self._project_with_pieces()
        project["status"] = "terminé"
        self.milo._save(project)
        self.assertNotIn("final", self.milo.get(project["id"]))
        detail = self.milo.project_detail(project["id"])
        self.assertEqual(detail["final"]["status"], "assemblé")
        self.assertTrue(detail["html_previews"][0]["final"])


class MiloLearningTest(MiloTest):
    def test_journal_feedback_and_avoid(self):
        project = self.milo.create("Crée une application de suivi")
        done = self.milo.run(project["id"])
        journal = self.milo.journal()
        self.assertTrue(any(e["kind"] == "attempt" for e in journal))
        code = [t for t in done["tasks"] if t["type"] == "code"][0]
        self.milo.feedback(project["id"], code["id"], "pas bien")
        self.assertTrue(any(e["kind"] == "feedback" for e in self.milo.journal()))
        # Trois échecs journalisés sur qwen-plus pour le code : il doit être évité.
        for _ in range(3):
            self.milo._journal({"kind": "attempt", "type": "code", "difficulty": "moyenne",
                                "provider": "qwen", "model": "qwen-plus", "tier": 2,
                                "cost_usd": 0.001, "ok": False, "escalated": True})
        learned = self.milo.learning()
        self.assertIn("qwen-plus", learned["avoid"].get("code|qwen", []))
        self.assertEqual(learned["tier_bonus"].get("code|moyenne"), 1)
        plan = self.milo.plan("Crée une application de suivi")
        code2 = [t for t in plan["tasks"] if t["type"] == "code"][0]
        self.assertNotEqual(code2["model"], "qwen-plus")
        self.assertTrue(plan["learning_notes"])


FREE_MODELS = MODELS + ["gemini:gemini-helium", "qwen:qwen-turbo"]


class MiloFreeModeTest(unittest.TestCase):
    """Mode gratuit par défaut : local + Helium + Qwen gratuit, jamais Claude/GPT."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = Settings(home / "settings.json")  # défaut : mode gratuit
        self.keys = SecretStore(home / "keys.json")
        self.brain = FakeBrain(FREE_MODELS)
        self.milo = Milo(self.settings, self.keys, self.brain, home)

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_on_and_migration_keeps_settings(self):
        home = Path(self.tmp.name) / "ancien"
        home.mkdir()
        (home / "settings.json").write_text(json.dumps(
            {"assistant_name": "Milo", "milo_budget_project_usd": 9.0}), encoding="utf-8")
        migrated = Settings(home / "settings.json")
        self.assertIs(migrated.get("milo_free_mode"), True)
        self.assertEqual(migrated.get("milo_budget_project_usd"), 9.0)
        migrated.update({"milo_free_mode": False})
        self.assertIs(Settings(home / "settings.json").get("milo_free_mode"), False)

    def test_plan_free_only_budget_zero(self):
        plan = self.milo.plan("Crée une application de suivi avec un logo")
        self.assertTrue(plan["free_mode"])
        self.assertEqual(plan["estimate_usd"], 0.0)
        self.assertEqual(plan["budget_usd"], 0.0)
        for t in plan["tasks"]:
            self.assertIn(t["provider"], ("ollama", "gemini", "qwen"), t)
            self.assertEqual(t["estimate_usd"], 0.0)
            if t["provider"] == "gemini":
                self.assertIn(t["model"], ("gemini-helium", "gemini-4-helium"))
            if t["provider"] == "qwen":
                self.assertIn(t["model"], ("qwen-flash", "qwen-turbo"))
        code = [t for t in plan["tasks"] if t["type"] == "code"][0]
        self.assertEqual(code["provider"], "qwen")
        review = [t for t in plan["tasks"] if t["type"] == "review"][0]
        self.assertEqual(review["provider"], "ollama")

    def test_run_never_calls_paid_and_costs_zero(self):
        project = self.milo.create("Crée une application de suivi")
        done = self.milo.run(project["id"])
        self.assertEqual(done["status"], "terminé")
        self.assertEqual(done["spent_usd"], 0.0)
        called = [c for c in self.brain.calls]
        self.assertFalse(any(c.startswith(("anthropic:", "openai:")) for c in called), called)
        self.assertFalse(any("qwen-plus" in c or "qwen-max" in c or "gemini-pro" in c
                             or "gemini-flash" in c for c in called), called)

    def test_free_agent_failure_falls_back_to_local(self):
        project = self.milo.create("Crée une application de suivi")

        def quota(ref, system, messages, max_tokens=4096):
            if ref.startswith(("qwen:", "gemini:")):
                raise RuntimeError("quota gratuit épuisé")
            return "Résultat local complet et détaillé, prêt à utiliser tel quel."

        done = self.milo.run(project["id"], complete=quota)
        self.assertEqual(done["status"], "terminé")
        self.assertEqual(done["spent_usd"], 0.0)
        code = [t for t in done["tasks"] if t["type"] == "code"][0]
        self.assertEqual(code["provider"], "ollama")
        self.assertIn("Repli gratuit", code["error"])

    def test_old_paid_project_remapped_to_free(self):
        self.settings.update({"milo_free_mode": False})
        project = self.milo.create("Crée une application de suivi")
        for t in project["tasks"]:
            t["provider"] = "anthropic"
        self.milo._save(project)
        self.settings.update({"milo_free_mode": True})
        done = self.milo.run(project["id"])
        self.assertEqual(done["status"], "terminé")
        self.assertFalse(any(c.startswith(("anthropic:", "openai:")) for c in self.brain.calls))

    def test_assembly_free_cost_zero_never_paid(self):
        project = self.milo.create("Crée une application de suivi")
        done = self.milo.run(project["id"])
        self.assertEqual(done["status"], "terminé")
        self.assertEqual(done["final"]["status"], "assemblé")
        self.assertEqual(done["final"]["cost_usd"], 0.0)
        self.assertEqual(done["spent_usd"], 0.0)
        self.assertFalse(any(c.startswith(("anthropic:", "openai:")) for c in self.brain.calls))
        ws = self.milo.dir / project["id"]
        self.assertTrue((ws / "resultat" / "index.html").is_file())
        detail = self.milo.project_detail(project["id"])
        self.assertTrue(detail["html_previews"][0]["final"])

    def test_disabling_restores_full_routing(self):
        self.settings.update({"milo_free_mode": False})
        plan = self.milo.plan("Crée une application de suivi")
        self.assertFalse(plan["free_mode"])
        self.assertGreater(plan["estimate_usd"], 0)
        review = [t for t in plan["tasks"] if t["type"] == "review"][0]
        self.assertEqual(review["provider"], "anthropic")


class MiloStrengthsTest(unittest.TestCase):
    """Répartition selon les points forts : fiches, explication, apprentissage."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = Settings(home / "settings.json")
        self.keys = SecretStore(home / "keys.json")
        # Sans Ollama, le plan vient des règles locales : tous les types de
        # tâches demandés par l'idée sont présents, de façon déterministe.
        self.brain = FakeBrain([m for m in FREE_MODELS if not m.startswith("ollama:")]
                               + ["ollama:qwen3:4b"])
        self.milo = Milo(self.settings, self.keys, self.brain, home)

    def tearDown(self):
        self.tmp.cleanup()

    def _by_type(self, plan):
        return {t["type"]: t for t in plan["tasks"]}

    def test_strengths_sheets_complete_and_visible(self):
        view = self.milo.strengths_view()
        labels = [f["label"] for f in view["fiches"]]
        self.assertEqual(labels, ["Claude", "ChatGPT", "Gemini", "Qwen", "Local (Ollama)"])
        for fiche in view["fiches"]:
            self.assertTrue(fiche["forces"] and fiche["faiblesses"], fiche["label"])
            self.assertTrue(fiche["resume"] and fiche["cout"] and fiche["limites"])
            self.assertEqual(set(fiche["scores"]),
                             {"architecture", "code", "design", "image", "longdoc",
                              "review", "writing", "research", "general"})
            self.assertEqual(set(fiche["niveaux"]), {"1", "2", "3"})

    def test_free_distribution_by_strength_and_explained(self):
        # Mode gratuit par défaut : chaque tâche chez son spécialiste gratuit.
        plan = self.milo.plan(
            "Crée une application de suivi avec une belle interface, un logo, "
            "une illustration et une documentation")
        tasks = self._by_type(plan)
        self.assertEqual(tasks["code"]["provider"], "qwen")
        self.assertEqual(tasks["design"]["provider"], "gemini")
        self.assertEqual(tasks["review"]["provider"], "ollama")
        for t in plan["tasks"]:
            self.assertIn(t["provider"], ("ollama", "gemini", "qwen"), t)
            self.assertEqual(t["estimate_usd"], 0.0)
            self.assertTrue(t["why"], t)  # chaque choix expliqué en une phrase
            self.assertIn("→", t["why"])
        self.assertIn("Code → Qwen : son point fort", tasks["code"]["why"])
        self.assertIn("gratuit", tasks["code"]["why"])
        self.assertEqual(plan["distribution"], [t["why"] for t in plan["tasks"] if t["why"]])
        self.assertEqual(plan["estimate_usd"], 0.0)

    def test_paid_distribution_by_strength(self):
        self.settings.update({"milo_free_mode": False})
        plan = self.milo.plan(
            "Crée une application de suivi avec une belle interface, un logo, "
            "une illustration et une documentation")
        tasks = self._by_type(plan)
        self.assertEqual(tasks["code"]["provider"], "qwen")        # code en volume, pas cher
        self.assertEqual(tasks["design"]["provider"], "openai")    # graphismes
        self.assertEqual(tasks["review"]["provider"], "anthropic")  # revue difficile
        self.assertIn("Revue", tasks["review"]["why"])
        self.assertIn("Claude", tasks["review"]["why"])

    def test_unavailable_provider_skipped(self):
        # Sans clé Qwen, le code va à la meilleure IA disponible suivante.
        self.settings.update({"milo_free_mode": False})
        self.brain.models = [m for m in self.brain.models if not m.startswith("qwen:")]
        plan = self.milo.plan("Crée une application de suivi")
        code = self._by_type(plan)["code"]
        self.assertNotEqual(code["provider"], "qwen")
        self.assertTrue(code["why"])

    def test_editable_sheets_change_distribution(self):
        # Maxence met le code local à 10/10 : la répartition suit sa fiche.
        self.settings.update({"milo_strengths": {"ollama": {"scores": {"code": 10}}}})
        plan = self.milo.plan("Crée une application de suivi")
        self.assertEqual(self._by_type(plan)["code"]["provider"], "ollama")
        # Notes bornées et fiches abîmées ignorées sans casser la répartition.
        self.settings.update({"milo_strengths": {"ollama": {"scores": {"code": 99}},
                                                 "inconnu": {"scores": {"code": 10}}}})
        self.assertEqual(self.milo.strengths()["ollama"]["scores"]["code"], 10.0)
        self.assertTrue(self.milo.plan("Crée une application de suivi")["tasks"])

    def test_learning_avoids_repeated_failures_and_favors_success(self):
        self.settings.update({"milo_free_mode": False})
        before = self._by_type(self.milo.plan("Crée une application de suivi"))["code"]
        self.assertEqual(before["provider"], "qwen")
        for _ in range(4):  # Qwen rate le code, encore et encore
            self.milo._journal({"kind": "attempt", "type": "code", "difficulty": "moyenne",
                                "provider": "qwen", "model": "qwen-plus", "tier": 2,
                                "cost_usd": 0.001, "ok": False, "escalated": True})
        learned = self.milo.learning()
        self.assertLess(learned["adjustments"]["code|qwen"]["adjustment"], -5)
        self.assertTrue(any("Qwen évité" in n for n in learned["notes"]))
        after = self._by_type(self.milo.plan("Crée une application de suivi"))["code"]
        self.assertNotEqual(after["provider"], "qwen")  # Milo l'évite pour le code
        # Réversible : réinitialisation = journal archivé, ajustements effacés.
        out = self.milo.reset_learning()
        self.assertTrue(out["reset"] and out["archive"])
        self.assertEqual(self.milo.learning()["adjustments"], {})
        again = self._by_type(self.milo.plan("Crée une application de suivi"))["code"]
        self.assertEqual(again["provider"], "qwen")
        # Réussites répétées : l'IA est favorisée, ajustement positif visible.
        for _ in range(4):
            self.milo._journal({"kind": "attempt", "type": "code", "difficulty": "moyenne",
                                "provider": "qwen", "model": "qwen-plus", "tier": 2,
                                "cost_usd": 0.001, "ok": True, "escalated": False})
        self.milo._journal({"kind": "feedback", "type": "code", "provider": "qwen",
                            "model": "qwen-plus", "rating": "bien"})
        learned = self.milo.learning()
        self.assertGreater(learned["adjustments"]["code|qwen"]["adjustment"], 5)
        self.assertTrue(any("Qwen favorisé" in n for n in learned["notes"]))

    def test_strengths_api_routes(self):
        class App:
            settings = self.settings
            milo = self.milo
            remote_httpd = None
            ws = None
        view = milo_api.handle(App(), "GET", "/api/milo/strengths", {}, lambda: {})
        self.assertEqual(len(view["fiches"]), 5)
        out = milo_api.handle(App(), "POST", "/api/milo/learning/reset", {}, lambda: {})
        self.assertTrue(out["reset"])

    def test_ui_strengths_section_and_why(self):
        root = Path(__file__).resolve().parent.parent
        panels = (root / "ui" / "panels.tsx").read_text(encoding="utf-8")
        self.assertIn("Points forts des IA", panels)
        self.assertIn("/api/milo/strengths", panels)
        self.assertIn("milo_strengths", panels)
        milo_ui = (root / "ui" / "milo.tsx").read_text(encoding="utf-8")
        self.assertIn("t.why", milo_ui)


class MiloAiPagesImportTest(unittest.TestCase):
    """0.8.8 : pages IA semi-automatiques + import d'un projet commencé."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = Settings(home / "settings.json")  # mode gratuit par défaut
        self.keys = SecretStore(home / "keys.json")
        self.brain = FakeBrain(FREE_MODELS)
        self.milo = Milo(self.settings, self.keys, self.brain, home)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ai_pages_listed_addable_no_password(self):
        view = self.milo.ai_pages()
        urls = {p["label"]: p["url"] for p in view["pages"]}
        self.assertEqual(urls["Claude"], "https://claude.ai/new")
        self.assertEqual(urls["ChatGPT"], "https://chatgpt.com/")
        self.assertEqual(urls["Gemini"], "https://gemini.google.com/app")
        self.assertEqual(urls["Qwen"], "https://chat.qwen.ai/")
        self.assertIn("mot de passe", view["note"])
        view = self.milo.add_ai_page("Mistral", "https://chat.mistral.ai/")
        self.assertIn("Mistral", [p["label"] for p in view["pages"]])
        with self.assertRaises(ValueError):
            self.milo.add_ai_page("Faux", "http://example.com/")
        with self.assertRaises(ValueError):
            self.milo.add_ai_page("Faux", "https://user:secret@example.com/")
        saved = json.dumps(self.settings.all())
        self.assertNotIn("secret", saved)
        self.assertNotIn("password", saved.lower())
        # Session persistante : profil navigateur sur le PC, déjà en place.
        root = Path(__file__).resolve().parent.parent
        self.assertIn("launch_persistent_context", (root / "jarvis_core/browser.py").read_text(encoding="utf-8"))
        self.assertIn("browser-profile", (root / "jarvis_core/browser.py").read_text(encoding="utf-8"))
        self.assertIn("Pages IA", (root / "ui/browser.tsx").read_text(encoding="utf-8"))

    def test_gemini_page_prefers_system_browser(self):
        # 0.9.2 : Google refuse la connexion dans le navigateur intégré
        # (« pas assez sécurisé ») -> Gemini mis en avant dans le vrai navigateur.
        view = self.milo.ai_pages()
        by_id = {p["id"]: p for p in view["pages"]}
        self.assertTrue(by_id["gemini"]["prefer_system_browser"])
        for other in ("claude", "chatgpt", "qwen"):
            self.assertFalse(by_id[other]["prefer_system_browser"])
        self.assertIn("Se connecter dans Milo", view["note"])
        self.assertIn("Ouvrir dans mon navigateur", view["note"])
        self.assertIn("pas assez sécurisé", view["note"])
        root = Path(__file__).resolve().parent.parent
        browser_py = (root / "jarvis_core/browser.py").read_text(encoding="utf-8")
        ui = (root / "ui/browser.tsx").read_text(encoding="utf-8")
        self.assertIn("Ouvrir dans mon navigateur", ui)
        self.assertIn("Ouvrir dans Milo", ui)
        self.assertIn("prefer_system_browser", ui)
        self.assertIn('window.open(pg.url, "_blank", "noopener")', ui)
        self.assertIn("Se connecter dans Milo", ui)
        self.assertIn("/api/browser/connect-window", ui)
        self.assertIn("J'ai fini : revenir dans Milo", ui)
        # Fenêtre visible, même profil persistant, aucun contournement.
        self.assertIn("headless=not self.headed", browser_py)
        self.assertIn("def open_connect_window", browser_py)
        self.assertIn("def close_connect_window", browser_py)
        self.assertIn("launch_persistent_context", browser_py)
        # Aucun contournement : pas de drapeau furtif anti-détection.
        for flag in ("AutomationControlled", "disable-blink-features", "stealth"):
            self.assertNotIn(flag, browser_py)
        # Fenêtre de connexion : https seulement, invisible par défaut.
        from jarvis_core.browser import Browser, BrowserError, Chromium
        self.assertFalse(Chromium(Path(self.tmp.name), self.settings).headed)
        br = Browser.__new__(Browser)
        with self.assertRaises(BrowserError):
            br.open_connect_window("http://gemini.google.com/app")

    def test_manual_page_task_no_auto_send_then_result_assembled(self):
        plan = self.milo.plan("Crée une application de suivi")
        review = [t for t in plan["tasks"] if t["type"] == "review"][0]
        channels = {(c["channel"], c["provider"]) for c in review["candidates"]}
        self.assertIn(("page", "anthropic"), channels)   # Claude via sa page, sans crédits API
        self.assertTrue(any(c == "api" for c, _ in channels))
        project = self.milo.create("Crée une application de suivi")
        review = [t for t in project["tasks"] if t["type"] == "review"][0]
        self.milo.set_task_channel(project["id"], review["id"], "page", "anthropic")
        done = self.milo.run(project["id"])
        # Aucun envoi automatique : Claude n'est jamais appelé par l'API.
        self.assertFalse(any(c.startswith(("anthropic:", "openai:")) for c in self.brain.calls))
        review = [t for t in done["tasks"] if t["type"] == "review"][0]
        self.assertEqual(review["channel"], "page")
        self.assertEqual(review["status"], "à envoyer")
        self.assertEqual(done["status"], "en attente d'envoi manuel")
        prep = self.milo.prepare_task(project["id"], review["id"])
        self.assertEqual(prep["page_url"], "https://claude.ai/new")
        self.assertIn("application de suivi", prep["prompt"])
        self.milo.mark_task_sent(project["id"], review["id"])
        task = [t for t in self.milo.get(project["id"])["tasks"] if t["id"] == review["id"]][0]
        self.assertEqual(task["manual_status"], "envoyée, en attente du résultat")
        fetch = self.milo.prepare_task(project["id"], review["id"], fetch=True)
        self.assertIn("ne lit pas votre compte", fetch["message"])
        out = self.milo.submit_task_result(
            project["id"], review["id"],
            "Revue de Claude : tout est cohérent, voici la version finale vérifiée et complète.")
        self.assertEqual(out["status"], "terminé")
        task = [t for t in out["tasks"] if t["id"] == review["id"]][0]
        self.assertEqual(task["manual_status"], "résultat reçu")
        self.assertEqual(task["cost_usd"], 0.0)
        self.assertEqual(out["final"]["status"], "assemblé")
        detail = self.milo.project_detail(project["id"])
        self.assertTrue(detail["html_previews"][0]["final"])

    def test_result_file_import(self):
        project = self.milo.create("Crée une application de suivi")
        review = [t for t in project["tasks"] if t["type"] == "review"][0]
        self.milo.set_task_channel(project["id"], review["id"], "page", "anthropic")
        self.milo.run(project["id"])
        data = base64.b64encode("Résultat importé depuis un fichier, complet et vérifié.".encode()).decode()
        out = self.milo.submit_task_result(project["id"], review["id"], "",
                                           "revue.txt", f"data:text/plain;base64,{data}")
        self.assertEqual(out["status"], "terminé")
        ws = self.milo.dir / project["id"]
        self.assertTrue((ws / "imports" / "revue.txt").is_file())

    def test_import_pasted_claude_artefact(self):
        html = ("<!DOCTYPE html><html><head><title>Compteur</title></head><body>"
                "<h1>Compteur</h1><!-- TODO: ajouter le bouton reset -->"
                "<script>let n=0;</script></body></html>")
        project = self.milo.import_project(title="Mon compteur Claude", content=html)
        self.assertEqual(project["source"], "import")
        self.assertIn("fichier", project["import_summary"])
        self.assertTrue(any("TODO" in t for t in project["import_todos"]))
        self.assertTrue(project["tasks"])  # prochaines tâches proposées
        # Contexte importé transmis aux IA dans le prompt (une seule fois,
        # pas tronqué dans chaque brief).
        self.assertTrue(all("État du projet importé" in t["prompt"] for t in project["tasks"]))
        self.assertTrue(all("Projet importé" in t["brief"] for t in project["tasks"]))
        ws = self.milo.dir / project["id"]
        self.assertTrue((ws / "import" / "artefact-claude.html").is_file())
        self.assertTrue((ws / "ETAT-DU-PROJET.md").is_file())
        detail = self.milo.project_detail(project["id"])
        self.assertTrue(detail["html_previews"][0]["final"])  # état de départ à droite
        self.assertIn("Compteur", detail["html_previews"][0]["content"])

    def test_import_zip_and_github_validation(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("mon-projet/index.html", "<!DOCTYPE html><html><body><h1>Jeu</h1></body></html>")
            z.writestr("mon-projet/app.js", "// TODO: finir le niveau 2\nconsole.log('jeu');")
            z.writestr("../evil.txt", "ne doit pas sortir")
            z.writestr("mon-projet/node_modules/x.js", "ignore")
        data = base64.b64encode(buf.getvalue()).decode()
        project = self.milo.import_project(title="Jeu commencé", filename="jeu.zip",
                                           data_url=f"data:application/zip;base64,{data}")
        self.assertTrue(any(f.endswith("index.html") for f in project["imported_files"]))
        self.assertTrue(any(f.endswith("app.js") for f in project["imported_files"]))
        # Le chemin piégé ../evil.txt est neutralisé dans le dossier d'import,
        # jamais écrit hors du projet ; node_modules est ignoré.
        self.assertFalse(any(".." in f or "node_modules" in f for f in project["imported_files"]))
        ws = self.milo.dir / project["id"]
        self.assertFalse((ws.parent / "evil.txt").exists())
        self.assertIn("ZIP", project["import_source"])
        with self.assertRaises(ValueError):
            self.milo.import_project(github_url="https://example.com/compte/depot")
        with self.assertRaises(ValueError):
            self.milo.import_project()  # rien apporté

    def test_import_github_repo_mocked(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("depot-main/README.md", "# Mon projet\nTODO: terminer l'écran d'accueil, en détail.")
            z.writestr("depot-main/index.html", "<!DOCTYPE html><html><body>Accueil</body></html>")
        payload = buf.getvalue()

        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, n=-1): return payload
        import jarvis_core.milo as milo_mod
        class FakeOpener:
            def open(self, req, timeout=30): return FakeResp()
        original = milo_mod.https_opener
        milo_mod.https_opener = lambda *a: FakeOpener()
        try:
            project = self.milo.import_project(github_url="https://github.com/maxence/mon-projet")
        finally:
            milo_mod.https_opener = original
        self.assertEqual(project["import_source"], "GitHub maxence/mon-projet")
        self.assertIn("README.md", project["imported_files"])

    def test_ai_pages_and_import_api_routes(self):
        class App:
            settings = self.settings
            milo = self.milo
            remote_httpd = None
            ws = None
        view = milo_api.handle(App(), "GET", "/api/milo/ai-pages", {}, lambda: {})
        self.assertGreaterEqual(len(view["pages"]), 4)
        detail = milo_api.handle(App(), "POST", "/api/milo/import", {},
                                 lambda: {"title": "Guide", "content": "# Guide commencé\nTODO: finir le chapitre 2, en détail."})
        self.assertIn("import_summary", detail)
        self.assertTrue(detail["tasks"])
        ui = (Path(__file__).resolve().parent.parent / "ui/milo.tsx").read_text(encoding="utf-8")
        for label in ("Secours : navigateur interne de Milo", "Copier le prompt",
                      "Récupérer le résultat dans Edge",
                      "Coller le résultat", "Importer un projet commencé"):
            self.assertIn(label, ui)


class MiloAgentsTest(unittest.TestCase):
    """Agents planifiés : création, horaire, pause, journal, confirmation packs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = Settings(home / "settings.json")
        self.keys = SecretStore(home / "keys.json")
        self.brain = FakeBrain(FREE_MODELS)
        self.milo = Milo(self.settings, self.keys, self.brain, home)

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_schedule_pause_delete(self):
        agent = self.milo.create_agent(
            "Ouvrir mes packs du soir", {"kind": "daily", "time": "18:30"},
            {"type": "game_packs", "url": "https://jeu.example/packs"})
        self.assertTrue(agent["enabled"])
        self.assertTrue(agent["next_run"] > agent["created"])
        self.assertTrue(agent["action"]["irreversible"])
        paused = self.milo.set_agent_enabled(agent["id"], False)
        self.assertFalse(paused["enabled"])
        self.assertIsNone(paused["next_run"])
        resumed = self.milo.set_agent_enabled(agent["id"], True)
        self.assertTrue(resumed["next_run"])
        self.milo.delete_agent(agent["id"])
        self.assertEqual(self.milo.agents_view()["agents"], [])
        with self.assertRaises(ValueError):
            self.milo.create_agent("Faux", {"kind": "daily", "time": "25:99"}, {"type": "remind"})
        with self.assertRaises(ValueError):
            self.milo.create_agent("Faux", {"kind": "manual"},
                                   {"type": "open_page", "url": "http://example.com/"})

    def test_game_packs_requires_confirmation(self):
        agent = self.milo.create_agent(
            "Packs", {"kind": "manual"},
            {"type": "game_packs", "url": "https://jeu.example/packs"})
        out = self.milo.run_agent(agent["id"])  # sans confirmation : rien ne se passe
        self.assertTrue(out["awaiting_confirmation"])
        self.assertEqual(out["open_url"], "")
        self.assertIn("n'ouvre jamais les packs tout seul", out["message"])
        self.assertIn("jamais de diamants", out["message"])
        self.assertIn("interdit l'automatisation", out["message"])
        self.assertTrue(out["confirmation_id"])
        out = self.milo.run_agent(agent["id"], confirm=True,
                                  confirmation_id=out["confirmation_id"])
        self.assertEqual(out["open_url"], "https://jeu.example/packs")
        self.assertIn("à vous de cliquer", out["message"])
        self.assertIn("rien dépensé", out["message"])
        saved = self.milo.agents_view()["agents"][0]
        self.assertEqual(len(saved["log"]), 2)  # journal des exécutions
        self.assertFalse(saved["awaiting_confirmation"])

    def test_due_agent_runs_and_journals(self):
        agent = self.milo.create_agent(
            "Rappel packs", {"kind": "interval", "interval_minutes": 30},
            {"type": "remind", "message": "Pense à tes packs !"})
        agents = self.milo._agents()
        agents[0]["next_run"] = 1  # échéance passée, exécution simulée
        self.milo._save_agents(agents)
        out = self.milo.run_due_agents(now=2000000000)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["message"], "Pense à tes packs !")
        saved = self.milo.agents_view()["agents"][0]
        self.assertTrue(saved["last_run"])
        self.assertTrue(saved["next_run"] > 2000000000)
        self.assertEqual(saved["log"][-1]["status"], "rappel")
        # En pause : plus d'exécution automatique.
        self.milo.set_agent_enabled(agent["id"], False)
        agents = self.milo._agents(); agents[0]["next_run"] = 1
        self.milo._save_agents(agents)
        self.assertEqual(self.milo.run_due_agents(now=2000000000), [])

    def test_agent_launch_project_and_api_routes(self):
        agent = self.milo.create_agent(
            "Projet du matin", {"kind": "manual"},
            {"type": "launch_project", "project_idea": "Crée une application de suivi"})
        out = self.milo.run_agent(agent["id"], launch=False)
        self.assertTrue(out["project_id"])
        self.assertIsNotNone(self.milo.get(out["project_id"]))

        class App:
            settings = self.settings
            milo = self.milo
            remote_httpd = None
            ws = None
        view = milo_api.handle(App(), "GET", "/api/milo/agents", {}, lambda: {})
        self.assertTrue(view["agents"])
        self.assertIn("confirmation", view["note"])
        self.assertIn("jamais de diamants", view["note"])
        ui = (Path(__file__).resolve().parent.parent / "ui/milo.tsx").read_text(encoding="utf-8")
        self.assertIn("Agents planifiés", ui)
        self.assertIn("Confirmer et ouvrir la page", ui)


class MiloProjectChatMigrationTest(unittest.TestCase):
    """0.9.0 : projets comme Claude (chat dédié) + migration anciens projets."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.home = home
        self.settings = Settings(home / "settings.json")  # mode gratuit par défaut
        self.milo = Milo(self.settings, SecretStore(home / "keys.json"),
                         FakeBrain(models=["ollama:qwen3:4b", "gemini:gemini-helium",
                                           "qwen:qwen-flash"]), home)

    def tearDown(self):
        self.tmp.cleanup()

    def test_project_has_chat_and_modification_updates_final_free(self):
        project = self.milo.create("Crée un petit site compteur")
        self.assertTrue(project["chat"])
        self.milo.run(project["id"])
        out = self.milo.chat_message(project["id"], "Mets le bouton en vert", launch=False)
        self.assertEqual(out["chat"][-2]["role"], "user")
        self.assertIn("vert", out["chat"][-2]["text"])
        self.assertGreater(len(out["tasks"]), len(project["tasks"]))
        done = self.milo.run(project["id"])
        self.assertEqual(done["status"], "terminé")
        self.assertEqual(done["spent_usd"], 0.0)  # mode gratuit
        self.assertTrue(done["final"]["message"])
        self.assertIn("Résultat final mis à jour", done["chat"][-1]["text"])

    def test_migrate_legacy_projects_no_loss_idempotent(self):
        from jarvis_core import memory as mem
        from jarvis_core.workspace import Workspace
        store = mem.Store(self.home / "jarvis.db")
        ws = Workspace(store, self.home)
        old = ws.create_project("Mon jeu de vélo", "Finir le niveau 2")
        ws.update_project(old["id"], {"notes": "Penser au freinage"})
        with store.lock:
            store.db.execute("INSERT INTO conversations(id,title,created,updated,project_id) "
                             "VALUES('c1','Discussion vélo',1,2,?)", (old["id"],))
            store.db.execute("INSERT INTO messages(conv_id,role,content,created) "
                             "VALUES('c1','user','Ajoute un saut',3)")
            store.db.commit()
        out = self.milo.migrate_legacy_projects(ws, store)
        self.assertEqual(out["migrated"], 1)
        self.assertTrue(Path(out["backup"]).is_file())
        projects = self.milo.list_projects()
        mig = [p for p in projects if p.get("legacy_id") == old["id"]]
        self.assertEqual(len(mig), 1)
        detail = self.milo.project_detail(mig[0]["id"])
        texts = " ".join(m["text"] for m in detail["chat"])
        self.assertIn("Ajoute un saut", texts)
        self.assertIn("freinage", detail["tasks"][0]["result"])
        # Anciennes données intactes + migration idempotente (retour arrière possible)
        self.assertIsNotNone(ws.project(old["id"]))
        self.assertEqual(self.milo.migrate_legacy_projects(ws, store)["migrated"], 0)


class MiloEdgeConnectorTest(unittest.TestCase):
    """1.9.4 : connecteur Edge semi-automatique (extension + pont local)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = Settings(home / "settings.json")
        self.keys = SecretStore(home / "keys.json")
        self.brain = FakeBrain(FREE_MODELS)
        self.milo = Milo(self.settings, self.keys, self.brain, home)
        project = self.milo.create("Crée une application de suivi")
        self.pid = project["id"]
        review = [t for t in project["tasks"] if t["type"] == "review"][0]
        self.tid = review["id"]
        # Dépendances terminées : ces tests visent Edge, pas le verrou
        # « pas avant les dépendances » (testé dans l'autre classe).
        for t in project["tasks"]:
            if t["id"] != self.tid:
                t["status"] = "terminée"; t["result"] = "fait"
        self.milo._save(project)
        self.milo.set_task_channel(self.pid, self.tid, "page", "anthropic")
        complete_dependencies(self.milo, self.pid, self.tid)

    def tearDown(self):
        self.tmp.cleanup()

    def _fake_extension(self, replies):
        """Extension simulée : poll -> commande -> résultat, comme background.js.
        Profil identifié, comme la vraie extension : une commande n'est
        prise que par le profil destinataire."""
        self.milo.edge_poll(0, "profil-principal", "Profil principal")
        def run():
            for reply in replies:
                command = self.milo.edge_poll(5, "profil-principal", "Profil principal")
                assert command, "commande Edge attendue"
                self.milo.edge_result(command["id"],
                                      {"profile_id": "profil-principal",
                                       "profile_label": "Profil principal",
                                       **reply(command)})
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    def test_status_token_and_pairing(self):
        st = self.milo.edge_status()
        self.assertEqual(st["state"], "non_installe")
        self.assertFalse(st["has_token"])
        self.assertTrue(st["extension_folder"].endswith("web/extension")
                        or st["extension_folder"].endswith("web\\extension"))
        # Sans jeton : erreur claire, aucun envoi.
        with self.assertRaisesRegex(ValueError, "non installé"):
            self.milo.edge_send_task(self.pid, self.tid)
        token = self.milo.edge_token(create=True)
        self.assertTrue(self.milo.check_edge_token(token))
        self.assertFalse(self.milo.check_edge_token("faux"))
        self.assertFalse(self.milo.check_edge_token(""))
        self.assertEqual(self.milo.edge_status()["state"], "non_appaire")
        # Jeton créé mais Edge fermé : erreur claire, copier/coller proposé.
        with self.assertRaisesRegex(ValueError, "non appairé ou Edge fermé"):
            self.milo.edge_send_task(self.pid, self.tid)
        # Régénération : l'ancien jeton meurt.
        token2 = self.milo.edge_token(regenerate=True)
        self.assertNotEqual(token, token2)
        self.assertFalse(self.milo.check_edge_token(token))
        self.assertTrue(self.milo.check_edge_token(token2))

    def test_fill_then_fetch_flow_simulated(self):
        self.milo.edge_token(create=True)
        seen = []
        def fill_reply(command):
            seen.append(command)
            self.assertEqual(command["action"], "fill")
            self.assertEqual(command["provider"], "anthropic")
            self.assertIn("application de suivi", command["prompt"])
            return {"ok": True, "message": "Prompt rempli dans Edge : cliquez vous-même Envoyer."}
        def fetch_reply(command):
            seen.append(command)
            self.assertEqual(command["action"], "fetch")
            return {"ok": True, "result": "Revue de Claude via Edge : tout est cohérent, "
                    "voici la version finale vérifiée et complète." + " Détail vérifié point par point, tâche par tâche." * 10}
        ext = self._fake_extension([fill_reply, fetch_reply])
        out = self.milo.edge_send_task(self.pid, self.tid)
        self.assertIn("cliquez vous-même Envoyer", out["message"])
        # Rempli mais pas envoyé : la tâche attend le clic Envoyer de Maxence.
        task = [t for t in self.milo.get(self.pid)["tasks"] if t["id"] == self.tid][0]
        self.assertEqual(task["status"], "en attente de ton clic Envoyer dans Edge")
        self.assertFalse(any(c.startswith(("anthropic:", "openai:")) for c in self.brain.calls))
        # Avant la confirmation d'envoi manuel : récupération interdite.
        with self.assertRaisesRegex(ValueError, "Pas encore envoyé"):
            self.milo.edge_fetch_task(self.pid, self.tid)
        self.milo.mark_task_sent(self.pid, self.tid)  # Maxence a cliqué Envoyer dans Edge
        out = self.milo.edge_fetch_task(self.pid, self.tid)
        ext.join(5)
        self.assertIn("Résultat récupéré depuis Edge", out["message"])
        task = [t for t in self.milo.get(self.pid)["tasks"] if t["id"] == self.tid][0]
        self.assertEqual(task["status"], "terminée")
        self.assertEqual(task["manual_status"], "résultat reçu")
        self.assertIn("via Edge", task["result"])
        self.assertEqual(len(seen), 2)

    def test_fetch_not_ready_and_extension_error(self):
        self.milo.edge_token(create=True)
        self.milo.mark_task_sent(self.pid, self.tid)
        ext = self._fake_extension([
            lambda c: {"ok": False, "message": "Réponse pas encore prête : l'IA répond encore."}])
        with self.assertRaisesRegex(ValueError, "pas encore prête"):
            self.milo.edge_fetch_task(self.pid, self.tid)
        ext.join(5)
        task = [t for t in self.milo.get(self.pid)["tasks"] if t["id"] == self.tid][0]
        self.assertNotEqual(task["status"], "terminée")

    def test_edge_api_routes_require_token(self):
        class App:
            settings = self.settings
            milo = self.milo
            remote_httpd = None
            ws = None
        with self.assertRaises(milo_api.Bad) as cm:
            milo_api.handle_edge(App(), "GET", "/api/edge/poll", {"wait": ["0"]}, lambda: {}, "")
        self.assertEqual(cm.exception.code, 401)
        token = self.milo.edge_token(create=True)
        out = milo_api.handle_edge(App(), "GET", "/api/edge/poll", {"wait": ["0"]}, lambda: {}, token)
        self.assertTrue(out["ok"])
        self.assertIsNone(out["command"])
        self.assertEqual(self.milo.edge_status()["state"], "connecte")
        # Routes UI : état + jeton affichage unique.
        view = milo_api.handle(App(), "GET", "/api/milo/edge/status", {}, lambda: {})
        self.assertIn("Connecteur Edge", view["label"])
        with self.assertRaises(milo_api.Bad) as cm:
            milo_api.handle(App(), "POST", "/api/milo/edge/token", {}, lambda: {})
        self.assertEqual(cm.exception.code, 409)

    def test_extension_manifest_permissions_minimal(self):
        root = Path(__file__).resolve().parent.parent
        manifest = json.loads((root / "web/extension/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["manifest_version"], 3)
        self.assertNotIn("<all_urls>", json.dumps(manifest))
        self.assertNotIn("cookies", manifest["permissions"])
        hosts = manifest["host_permissions"]
        for site in ("claude.ai", "chatgpt.com", "gemini.google.com", "chat.qwen.ai", "127.0.0.1"):
            self.assertTrue(any(site in h for h in hosts), site)
        for name in ("background.js", "content.js", "popup.html", "popup.js"):
            self.assertTrue((root / "web/extension" / name).is_file(), name)
        content = (root / "web/extension/content.js").read_text(encoding="utf-8")
        background = (root / "web/extension/background.js").read_text(encoding="utf-8")
        # Jamais d'envoi automatique : aucun clic sur un bouton Envoyer.
        self.assertNotIn(".click()", content)
        self.assertIn("jamais cliquer Envoyer", content)
        self.assertIn("/api/edge/poll", background)
        self.assertIn("X-Milo-Edge-Token", background)
        # Livrée par la mise à jour depuis 1.9.3 (web/ est déjà autorisé).
        from jarvis_core.updater import build_manifest, safe_path
        m = build_manifest(root, "1.9.6")
        self.assertIn("web/extension/manifest.json", m["files"])
        self.assertEqual(safe_path("web/extension/background.js"), "web/extension/background.js")
        # UI : état, notice d'installation, boutons par tâche.
        browser_ui = (root / "ui/browser.tsx").read_text(encoding="utf-8")
        for label in ("Connecteur Edge", "edge://extensions", "Mode développeur",
                      "Charger l'extension décompressée", "jeton d'appairage"):
            self.assertIn(label, browser_ui)
        milo_ui = (root / "ui/milo.tsx").read_text(encoding="utf-8")
        self.assertIn("Envoyer dans Edge", milo_ui)
        self.assertIn("Récupérer le résultat dans Edge", milo_ui)
        self.assertIn("Copier le prompt", milo_ui)  # repli manuel toujours là


    def test_edge_is_the_only_primary_path_internal_browser_is_backup(self):
        # Bug réel (test Edge de Maxence) : « Va chercher le résultat »
        # ouvrait le navigateur interne de Milo, où la conversation Edge
        # n'est pas. Edge connecté = un seul bouton principal de
        # récupération, qui lit l'onglet Edge via l'extension ; le flux
        # interne est un secours replié, jamais principal.
        root = Path(__file__).resolve().parent.parent
        ui = (root / "ui/milo.tsx").read_text(encoding="utf-8")
        self.assertIn("Récupérer le résultat dans Edge</button>", ui)
        self.assertIn('className="btn primary" disabled={!edgeConnected(t)}', ui)
        # Un seul bouton principal selon l'état, récupération seulement
        # après confirmation de l'envoi manuel.
        self.assertIn("edgeStep(t) === \"confirm-sent\"", ui)
        self.assertIn("J'ai cliqué Envoyer dans Edge</button>", ui)
        self.assertIn('edgeStep(t) === "fetch"', ui)
        self.assertIn("Secours : navigateur interne de Milo / copier-coller", ui)
        self.assertIn("Secours : va chercher le résultat (navigateur interne)", ui)
        self.assertIn("Secours : préparer l'envoi (navigateur interne)", ui)
        # L'ancien bouton principal a disparu, pour toutes les IA.
        self.assertNotIn('>Va chercher le résultat</button>', ui)
        self.assertNotIn(">Préparer l'envoi</button>", ui)
        # Edge non connecté : message clair, pas d'ouverture surprise.
        self.assertIn("Connecteur Edge pas connecté", ui)
        self.assertIn("Milo n'ouvrira pas son navigateur interne tout seul", ui)
        # Le secours replié vient après le bouton principal Edge.
        self.assertLess(ui.index("Récupérer le résultat dans Edge</button>"),
                        ui.index("Secours : navigateur interne de Milo"))
        # Backend : l'état connecté arrive à l'UI par compte, pour les
        # 4 IA Edge (Gemini, ChatGPT, Qwen, Claude).
        self.milo.edge_token(create=True)
        self.milo.edge_poll(0, "profil-principal", "Profil principal")
        detail = self.milo.project_detail(self.pid)
        task = [t for t in detail["tasks"] if t["id"] == self.tid][0]
        self.assertTrue(any(a["connected"] for a in task["accounts"]))
        for provider in ("gemini", "openai", "qwen", "anthropic"):
            accs = [a for a in self.milo.ai_accounts()
                    if a["provider"] == provider and a["is_default"]]
            self.assertTrue(accs and accs[0]["connected"], provider)


    def test_fragment_too_short_refused_and_delete_result(self):
        # Bug réel : lecture ChatGPT de 278 caractères (fragment) avait
        # terminé la tâche. Milo refuse et demande de réessayer.
        self.milo.edge_token(create=True)
        fragment = "Attention : les bibliothèques 3D peuvent nécessiter Internet. " * 4
        self.assertLess(len(fragment), 350)
        self.milo.mark_task_sent(self.pid, self.tid)
        ext = self._fake_extension([
            lambda c: {"ok": True, "result": fragment}])
        with self.assertRaisesRegex(ValueError, "fragment trop court"):
            self.milo.edge_fetch_task(self.pid, self.tid)
        ext.join(5)
        task = [t for t in self.milo.get(self.pid)["tasks"] if t["id"] == self.tid][0]
        self.assertNotEqual(task["status"], "terminée")
        self.assertEqual(task["manual_status"], "clique Récupérer le résultat")
        # Lecture robuste côté extension : attente fin de génération,
        # stabilité obligatoire, dernier bloc assistant seulement,
        # aucun repli paragraphes, Stop en français.
        root = Path(__file__).resolve().parent.parent
        content = (root / "web/extension/content.js").read_text(encoding="utf-8")
        for needle in ("isStable", "Arrêter", "Dernier bloc assistant SEULEMENT",
                       "Aucun repli", "readAnswer(msg.provider"):
            self.assertIn(needle, content)
        self.assertNotIn("slice(-3)", content)
        # Supprimer un résultat pas bon et recommencer.
        self.milo.submit_task_result(self.pid, self.tid, fragment)
        task = [t for t in self.milo.get(self.pid)["tasks"] if t["id"] == self.tid][0]
        self.assertEqual(task["status"], "terminée")
        project = self.milo.delete_task_result(self.pid, self.tid)
        task = [t for t in project["tasks"] if t["id"] == self.tid][0]
        self.assertEqual(task["result"], "")
        self.assertEqual(task["status"], "à envoyer")
        self.assertEqual(task["manual_status"], "à envoyer")
        self.assertNotIn("bibliothèques 3D",
                         json.dumps(project.get("final") or {}))
        with self.assertRaisesRegex(ValueError, "pas encore de résultat"):
            self.milo.delete_task_result(self.pid, self.tid)
        ui = (root / "ui/milo.tsx").read_text(encoding="utf-8")
        self.assertIn("Supprimer ce résultat et recommencer", ui)
        self.assertIn("window.confirm", ui)


class MiloEdgeRouting195Test(unittest.TestCase):
    """1.9.5 : pages Edge connectées = vrais agents en mode gratuit."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = Settings(home / "settings.json")  # mode gratuit par défaut
        self.keys = SecretStore(home / "keys.json")
        self.brain = FakeBrain(FREE_MODELS)
        self.milo = Milo(self.settings, self.keys, self.brain, home)

    def tearDown(self):
        self.tmp.cleanup()

    def _connect_edge(self):
        self.milo.edge_token(create=True)
        self.milo.edge_poll(0, "profil-principal", "Profil principal")
        self.assertTrue(self.milo.edge_status()["connected"])

    def test_edge_connected_routes_by_strengths_free(self):
        self._connect_edge()
        plan = self.milo.plan(
            "Crée une application complète avec interface design, image de logo, "
            "rédige la documentation et le code, architecture complexe et revue critique")
        self.assertTrue(plan["edge_pages_active"])
        self.assertEqual(plan["estimate_usd"], 0.0)
        by_type = {t["type"]: t for t in plan["tasks"]}
        # Chaque IA fait son point fort, jamais la même tâche à toutes.
        self.assertEqual((by_type["architecture"]["provider"], by_type["architecture"]["channel"]),
                         ("anthropic", "page"))
        self.assertEqual((by_type["review"]["provider"], by_type["review"]["channel"]),
                         ("anthropic", "page"))
        self.assertEqual((by_type["design"]["provider"], by_type["design"]["channel"]),
                         ("openai", "page"))
        self.assertEqual((by_type["writing"]["provider"], by_type["writing"]["channel"]),
                         ("openai", "page"))
        self.assertEqual((by_type["image"]["provider"], by_type["image"]["channel"]),
                         ("gemini", "page"))
        self.assertEqual((by_type["code"]["provider"], by_type["code"]["channel"]),
                         ("qwen", "page"))
        for t in plan["tasks"]:
            self.assertEqual(t["channel_label"], "Page Edge")
            self.assertIn("page Edge déjà connectée", t["why"])
            self.assertEqual(t["estimate_usd"], 0.0)
            # Le repli API gratuite/local reste proposé dans les candidats.
            self.assertTrue(any((c.get("channel") or "api") == "api" for c in t["candidates"]))

    def test_without_edge_fallback_free_api(self):
        plan = self.milo.plan("Crée une application de suivi avec design et documentation")
        self.assertFalse(plan["edge_pages_active"])
        for t in plan["tasks"]:
            self.assertEqual(t["channel"], "api")
            self.assertIn(t["provider"], ("ollama", "gemini", "qwen"))
        self.assertEqual(plan["estimate_usd"], 0.0)

    def test_explicit_edge_request_and_setting_off(self):
        plan = self.milo.plan("Demande à Gemini, ChatGPT et Claude via leurs pages dans Edge "
                              "de faire une application avec design et documentation")
        self.assertTrue(plan["edge_pages_active"])
        self.assertTrue(any(t["channel"] == "page" for t in plan["tasks"]))
        self.settings.update({"milo_edge_pages_free": False})
        self._connect_edge()
        plan = self.milo.plan("Crée une application de suivi avec design et documentation")
        self.assertFalse(plan["edge_pages_active"])
        self.assertTrue(all(t["channel"] == "api" for t in plan["tasks"]))

    def test_easy_framing_stays_local(self):
        self._connect_edge()
        learned = self.milo.learning()
        pages = self.milo._page_candidates("architecture", learned, "facile", True)
        ranked = self.milo._rank_providers(
            "architecture", "facile",
            {"ollama": ["qwen3.5:4b"], "gemini": ["gemini-helium"]},
            self.milo._prices(), learned)
        self.assertGreater(ranked[0]["score"], pages[0]["score"])
        self.assertEqual(ranked[0]["provider"], "ollama")

    def test_fill_state_tab_remembered_fetch_assembles_and_relaunches(self):
        self._connect_edge()
        project = self.milo.create("Crée une application de suivi")
        review = [t for t in project["tasks"] if t["type"] == "review"][0]
        self.assertEqual((review["provider"], review["channel"]), ("anthropic", "page"))
        complete_dependencies(self.milo, project["id"], review["id"])
        seen = []

        def fake_ext(replies):
            def run():
                for reply in replies:
                    command = self.milo.edge_poll(5, "profil-principal", "Profil principal")
                    assert command
                    seen.append(command)
                    self.milo.edge_result(command["id"],
                                          {"profile_id": "profil-principal",
                                           **reply(command)})
            t = threading.Thread(target=run, daemon=True)
            t.start()
            return t

        ext = fake_ext([
            lambda c: {"ok": True, "tab_url": "https://claude.ai/chat/abc", "tab_id": 42,
                       "message": "rempli"},
            lambda c: {"ok": True, "tab_url": "https://claude.ai/chat/abc", "tab_id": 42,
                       "result": "Revue de Claude via Edge : tout est cohérent, "
                                 "voici la version finale vérifiée et complète." + " Détail vérifié point par point, tâche par tâche." * 10},
        ])
        out = self.milo.edge_send_task(project["id"], review["id"])
        self.assertIn("en attente de ton clic Envoyer dans Edge", out["message"])
        task = [t for t in self.milo.get(project["id"])["tasks"] if t["id"] == review["id"]][0]
        self.assertEqual(task["manual_status"], "en attente de ton clic Envoyer dans Edge")
        self.assertEqual(task["edge_tab_url"], "https://claude.ai/chat/abc")
        # Aucun envoi automatique, aucune API Claude/ChatGPT appelée.
        self.assertFalse(any(c.startswith(("anthropic:", "openai:")) for c in self.brain.calls))
        with self.assertRaisesRegex(ValueError, "Pas encore envoyé"):
            self.milo.edge_fetch_task(project["id"], review["id"])
        self.milo.mark_task_sent(project["id"], review["id"])
        out = self.milo.edge_fetch_task(project["id"], review["id"])
        ext.join(5)
        # La récupération vise l'onglet mémorisé, pas le premier onglet venu.
        self.assertEqual(seen[1]["tab_id"], 42)
        self.assertEqual(seen[1]["tab_url"], "https://claude.ai/chat/abc")
        task = [t for t in self.milo.get(project["id"])["tasks"] if t["id"] == review["id"]][0]
        self.assertEqual(task["status"], "terminée")
        self.assertEqual(task["cost_usd"], 0.0)

    def test_fetch_not_ready_state(self):
        self._connect_edge()
        project = self.milo.create("Crée une application de suivi")
        review = [t for t in project["tasks"] if t["type"] == "review"][0]
        complete_dependencies(self.milo, project["id"], review["id"])

        self.milo.mark_task_sent(project["id"], review["id"])
        def run():
            command = self.milo.edge_poll(5, "profil-principal", "Profil principal")
            self.milo.edge_result(command["id"],
                                  {"ok": False, "profile_id": "profil-principal",
                                   "message": "Réponse pas encore prête."})
        t = threading.Thread(target=run, daemon=True)
        t.start()
        with self.assertRaisesRegex(ValueError, "pas encore prête"):
            self.milo.edge_fetch_task(project["id"], review["id"])
        t.join(5)
        task = [x for x in self.milo.get(project["id"])["tasks"] if x["id"] == review["id"]][0]
        self.assertEqual(task["manual_status"], "clique Récupérer le résultat")

    def test_ui_and_extension_195(self):
        root = Path(__file__).resolve().parent.parent
        milo_ui = (root / "ui/milo.tsx").read_text(encoding="utf-8")
        self.assertIn("canal {t.channel_label", milo_ui)
        self.assertIn("en attente de ton clic Envoyer dans Edge", milo_ui)
        panels = (root / "ui/panels.tsx").read_text(encoding="utf-8")
        self.assertIn("Utiliser les pages Edge en mode gratuit", panels)
        self.assertIn("milo_edge_pages_free", panels)
        background = (root / "web/extension/background.js").read_text(encoding="utf-8")
        self.assertIn("command.tab_id", background)
        self.assertIn("a été fermé dans Edge", background)
        content = (root / "web/extension/content.js").read_text(encoding="utf-8")
        self.assertNotIn(".click()", content)  # jamais d'envoi automatique


class MiloSecondAccount196Test(unittest.TestCase):
    """1.9.6 : deuxième compte par IA, choix manuel en un clic.

    Claude principal (plus de tokens) et Claude secondaire gratuit vivent
    dans deux profils Edge distincts. La répartition choisit l'IA ; le
    compte reste le clic de Maxence. Aucune bascule automatique cachée,
    une commande adressée au secondaire n'est jamais prise par le principal.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = Settings(home / "settings.json")  # mode gratuit
        self.keys = SecretStore(home / "keys.json")
        self.brain = FakeBrain(FREE_MODELS)
        self.milo = Milo(self.settings, self.keys, self.brain, home)
        self.milo.edge_token(create=True)
        # Deux profils Edge se signalent : principal + secondaire.
        self.milo.edge_poll(0, "profil-principal", "Profil principal")
        self.milo.edge_poll(0, "profil-secondaire", "Claude secondaire")
        project = self.milo.create("Crée une application de suivi")
        self.pid = project["id"]
        self.review = [t for t in project["tasks"] if t["type"] == "review"][0]
        self.assertEqual((self.review["provider"], self.review["channel"]),
                         ("anthropic", "page"))
        complete_dependencies(self.milo, self.pid, self.review["id"])

    def tearDown(self):
        self.tmp.cleanup()

    def _add_secondary(self):
        view = self.milo.add_ai_account("anthropic", "Claude secondaire",
                                        "profil-secondaire")
        accounts = [a for a in view["accounts"] if a["provider"] == "anthropic"]
        self.assertEqual([a["label"] for a in accounts],
                         ["Claude principal", "Claude secondaire"])
        return accounts

    def test_accounts_default_add_rename_delete(self):
        accounts = self.milo.ai_accounts()
        labels = [a["label"] for a in accounts]
        for expected in ("Claude principal", "ChatGPT principal",
                         "Gemini principal", "Qwen principal"):
            self.assertIn(expected, labels)
        principal, secondary = self._add_secondary()
        self.assertTrue(principal["is_default"])
        self.assertTrue(secondary["connected"])
        self.assertIn("Claude secondaire", secondary["state_label"])
        # Doublon refusé, principal renommable mais pas supprimable.
        with self.assertRaisesRegex(ValueError, "existe déjà"):
            self.milo.add_ai_account("anthropic", "Claude secondaire")
        with self.assertRaisesRegex(ValueError, "principal reste"):
            self.milo.delete_ai_account(principal["id"])
        view = self.milo.update_ai_account(secondary["id"], label="Claude gratuit")
        self.assertIn("Claude gratuit", [a["label"] for a in view["accounts"]])
        view = self.milo.delete_ai_account(secondary["id"])
        self.assertNotIn("Claude gratuit", [a["label"] for a in view["accounts"]])
        # Profils Edge visibles avec leur état, par compte.
        profiles = {p["id"]: p for p in self.milo.edge_status()["profiles"]}
        self.assertTrue(profiles["profil-principal"]["connected"])
        self.assertEqual(profiles["profil-secondaire"]["label"], "Claude secondaire")

    def test_secondary_command_never_taken_by_principal(self):
        _principal, secondary = self._add_secondary()
        seen = {}

        def principal_ext():
            # Le profil principal interroge : il ne doit RIEN recevoir.
            seen["principal"] = self.milo.edge_poll(1, "profil-principal",
                                                    "Profil principal")

        def secondary_ext():
            command = self.milo.edge_poll(5, "profil-secondaire", "Claude secondaire")
            seen["command"] = command
            self.milo.edge_result(command["id"], {
                "ok": True, "tab_url": "https://claude.ai/chat/secondaire",
                "tab_id": 7, "profile_id": "profil-secondaire",
                "profile_label": "Claude secondaire", "message": "rempli"})

        t1 = threading.Thread(target=principal_ext, daemon=True); t1.start()
        t2 = threading.Thread(target=secondary_ext, daemon=True); t2.start()
        out = self.milo.edge_send_task(self.pid, self.review["id"], secondary["id"])
        t1.join(5); t2.join(5)
        self.assertIsNone(seen["principal"])  # pas volée par le principal
        self.assertEqual(seen["command"]["target_profile_id"], "profil-secondaire")
        self.assertEqual(seen["command"]["account_label"], "Claude secondaire")
        self.assertIn("Claude secondaire", out["message"])
        task = [t for t in self.milo.get(self.pid)["tasks"]
                if t["id"] == self.review["id"]][0]
        self.assertEqual(task["account_label"], "Claude secondaire")
        self.assertEqual(task["edge_profile_id"], "profil-secondaire")
        self.assertEqual(task["manual_status"],
                         "en attente de ton clic Envoyer dans Edge")
        # Aucune API Claude appelée, aucun envoi automatique.
        self.assertFalse(any(c.startswith("anthropic:") for c in self.brain.calls))

    def test_fetch_reads_same_profile_and_account(self):
        _principal, secondary = self._add_secondary()

        def ext(replies):
            def run():
                for reply in replies:
                    command = self.milo.edge_poll(5, "profil-secondaire",
                                                  "Claude secondaire")
                    assert command
                    self.milo.edge_result(command["id"], reply(command))
            t = threading.Thread(target=run, daemon=True); t.start(); return t

        t = ext([
            lambda c: {"ok": True, "tab_url": "https://claude.ai/chat/sec",
                       "tab_id": 9, "profile_id": "profil-secondaire",
                       "profile_label": "Claude secondaire", "message": "rempli"},
            lambda c: {"ok": True, "tab_url": "https://claude.ai/chat/sec",
                       "tab_id": 9, "profile_id": "profil-secondaire",
                       "result": "Revue du compte secondaire : tout est cohérent, "
                                 "voici la version finale complète et vérifiée." + " Détail vérifié point par point, tâche par tâche." * 10},
        ])
        self.milo.edge_send_task(self.pid, self.review["id"], secondary["id"])
        with self.assertRaisesRegex(ValueError, "Pas encore envoyé"):
            self.milo.edge_fetch_task(self.pid, self.review["id"])
        self.milo.mark_task_sent(self.pid, self.review["id"])
        out = self.milo.edge_fetch_task(self.pid, self.review["id"])
        t.join(5)
        self.assertIn("Claude secondaire", out["message"])
        task = [x for x in self.milo.get(self.pid)["tasks"]
                if x["id"] == self.review["id"]][0]
        self.assertEqual(task["status"], "terminée")
        self.assertIn("secondaire", task["result"])

    def test_unlinked_or_closed_profile_clear_errors(self):
        view = self.milo.add_ai_account("anthropic", "Claude secondaire")
        secondary = [a for a in view["accounts"]
                     if a["label"] == "Claude secondaire"][0]
        # Pas encore relié à un profil : erreur claire, aucun envoi deviné.
        with self.assertRaisesRegex(ValueError, "pas encore relié à un profil Edge"):
            self.milo.edge_send_task(self.pid, self.review["id"], secondary["id"])
        # Relié à un profil jamais vu / fermé : erreur claire aussi.
        self.milo.update_ai_account(secondary["id"], profile_id="profil-ferme")
        with self.assertRaisesRegex(ValueError, "fermé ou extension absente"):
            self.milo.edge_send_task(self.pid, self.review["id"], secondary["id"])
        # Compte inconnu : refusé, jamais de repli silencieux sur un autre.
        with self.assertRaisesRegex(ValueError, "n'existe plus"):
            self.milo.edge_send_task(self.pid, self.review["id"], "compte-inconnu")

    def test_routing_chooses_ai_account_stays_manual(self):
        self._add_secondary()
        plan = self.milo.plan("Crée une application avec architecture et revue critique")
        review = [t for t in plan["tasks"] if t["type"] == "review"][0]
        # L'IA est choisie par points forts ; le compte par défaut est le
        # principal, le secondaire est proposé en choix, pas imposé.
        self.assertEqual(review["account_label"], "Claude principal")
        self.assertEqual([a["label"] for a in review["accounts"]],
                         ["Claude principal", "Claude secondaire"])
        self.assertEqual(plan["estimate_usd"], 0.0)

    def test_accounts_api_routes_and_poll_profile(self):
        class App:
            settings = self.settings
            milo = self.milo
            remote_httpd = None
            ws = None
        view = milo_api.handle(App(), "POST", "/api/milo/ai-accounts", {},
                               lambda: {"provider": "anthropic",
                                        "label": "Claude secondaire",
                                        "profile_id": "profil-secondaire"})
        secondary = [a for a in view["accounts"]
                     if a["label"] == "Claude secondaire"][0]
        view = milo_api.handle(App(), "POST",
                               f"/api/milo/ai-accounts/{secondary['id']}", {},
                               lambda: {"label": "Claude gratuit"})
        self.assertIn("Claude gratuit", [a["label"] for a in view["accounts"]])
        view = milo_api.handle(App(), "DELETE",
                               f"/api/milo/ai-accounts/{secondary['id']}", {},
                               lambda: {})
        self.assertNotIn("Claude gratuit", [a["label"] for a in view["accounts"]])
        # Poll extension avec identité de profil (jeton requis, comme avant).
        token = self.milo.edge_token()
        out = milo_api.handle_edge(
            App(), "GET", "/api/edge/poll",
            {"wait": ["0"], "profile": ["profil-secondaire"],
             "label": ["Claude secondaire"]}, lambda: {}, token)
        self.assertTrue(out["ok"])
        profiles = {p["id"]: p for p in self.milo.edge_status()["profiles"]}
        self.assertTrue(profiles["profil-secondaire"]["connected"])

    def test_ui_and_extension_196(self):
        root = Path(__file__).resolve().parent.parent
        browser_ui = (root / "ui/browser.tsx").read_text(encoding="utf-8")
        for label in ("Comptes par IA", "Claude secondaire", "Ajouter un profil",
                      "aucune bascule automatique", "Ajouter ce compte"):
            self.assertIn(label, browser_ui)
        milo_ui = (root / "ui/milo.tsx").read_text(encoding="utf-8")
        self.assertIn("account_id: acc.id", milo_ui)  # un bouton par compte
        self.assertIn("aucune bascule automatique", milo_ui)
        self.assertIn("Copier le prompt", milo_ui)  # repli manuel toujours là
        background = (root / "web/extension/background.js").read_text(encoding="utf-8")
        self.assertIn("miloProfileId", background)
        self.assertIn("profile=", background)
        popup = (root / "web/extension/popup.html").read_text(encoding="utf-8")
        self.assertIn("Nom de ce profil Edge", popup)
        self.assertIn("Claude secondaire", popup)
        content = (root / "web/extension/content.js").read_text(encoding="utf-8")
        self.assertNotIn(".click()", content)  # jamais d'envoi automatique
        manifest = json.loads((root / "web/extension/manifest.json")
                              .read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "1.9.11")
        self.assertNotIn("cookies", manifest["permissions"])


class MiloMobile197Test(unittest.TestCase):
    """1.9.7 : Milo mobile, chatbot PWA sur le téléphone, via Tailscale."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = Settings(home / "settings.json")
        self.keys = SecretStore(home / "keys.json")
        self.milo = Milo(self.settings, self.keys, FakeBrain(FREE_MODELS), home)
        self.token = self.milo.remote_token(create=True)
        self.httpd = serve_remote(self.milo, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.tmp.cleanup()

    def call(self, method, path, body=None, auth=None, headers=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json",
                     **({"Authorization": f"Bearer {auth}"} if auth else {}),
                     **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                raw = r.read()
                return r.status, raw, dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def jcall(self, *a, **kw):
        code, raw, _ = self.call(*a, **kw)
        return code, json.loads(raw)

    def test_mobile_shell_pwa_without_token(self):
        code, raw, headers = self.call("GET", "/milo/mobile/")
        self.assertEqual(code, 200)
        html = raw.decode("utf-8")
        for label in ("Milo mobile", "manifest.webmanifest", "SpeechRecognition",
                       "milo-mobile-token", "Ajouter à l'écran d'accueil",
                       "speechSynthesis"):
            self.assertIn(label, html)
        self.assertNotIn(self.token, html)
        self.assertIn("frame-ancestors 'none'", headers.get("Content-Security-Policy", ""))
        code, raw, _ = self.call("GET", "/milo/mobile/manifest.webmanifest")
        manifest = json.loads(raw)
        self.assertEqual((code, manifest["display"], manifest["start_url"]),
                         (200, "standalone", "/milo/mobile/"))
        code, raw, _ = self.call("GET", "/milo/mobile/sw.js")
        self.assertEqual(code, 200)
        self.assertIn("/milo/orders", raw.decode())  # jamais l'API en cache

    def test_mobile_orders_history_status_and_chat(self):
        self.assertEqual(self.jcall("GET", "/milo/orders")[0], 401)
        self.assertEqual(self.jcall("GET", "/milo/orders", auth="faux")[0], 401)
        code, order = self.jcall("POST", "/milo/orders",
                                 {"idea": "Crée une application de suivi",
                                  "source": "mobile"}, auth=self.token)
        self.assertEqual(code, 201)
        code, listing = self.jcall("GET", "/milo/orders?limit=5", auth=self.token)
        self.assertEqual(code, 200)
        self.assertEqual([o["order_id"] for o in listing["orders"]],
                         [order["order_id"]])
        self.assertEqual(listing["orders"][0]["source"], "mobile")
        code, status = self.jcall("GET", f"/milo/orders/{order['order_id']}",
                                  auth=self.token)
        self.assertEqual(code, 200)
        for key in ("progress", "final_text", "chat", "tasks"):
            self.assertIn(key, status)
        code, status = self.jcall("POST", f"/milo/orders/{order['order_id']}/chat",
                                  {"text": "Ajoute un bouton bleu"}, auth=self.token)
        self.assertEqual(code, 200)
        self.assertTrue(any("bouton bleu" in c["text"] for c in status["chat"]))
        self.assertEqual(self.jcall("POST", "/milo/orders/inconnu/chat",
                                    {"text": "salut"}, auth=self.token)[0], 404)

    def test_mobile_host_and_origin_guard(self):
        code, body = self.jcall("GET", "/milo/orders", auth=self.token,
                                headers={"Host": "evil.example.com"})
        self.assertEqual(code, 403)
        self.assertIn("Tailscale", body["error"])
        code, _ = self.jcall("GET", "/milo/orders", auth=self.token,
                             headers={"Origin": "https://evil.example.com"})
        self.assertEqual(code, 403)
        code, _ = self.jcall("GET", "/milo/health",
                             headers={"Host": "pcmaxou.tail7248ef.ts.net"})
        self.assertEqual(code, 200)
        # L'interface locale n'est jamais servie par le pont distant.
        self.assertEqual(self.jcall("GET", "/", auth=self.token)[0], 404)
        self.assertEqual(self.jcall("GET", "/api/milo/projects",
                                    auth=self.token)[0], 404)

    def test_mobile_notice_and_version(self):
        root = Path(__file__).resolve().parent.parent
        panels = (root / "ui/panels.tsx").read_text(encoding="utf-8")
        for label in ("Milo mobile", "Ajouter à l'écran d'accueil", "Tailscale"):
            self.assertIn(label, panels)
        readme = (root / "README.md").read_text(encoding="utf-8")
        self.assertIn("Milo mobile", readme)
        self.assertIn("/milo/mobile/", readme)
        from jarvis_core import __version__
        self.assertEqual(__version__, "1.9.11")


class MiloEdgeLongResult198Test(unittest.TestCase):
    """1.9.8 : réponses Edge longues entières, jamais coupées en silence.

    Bug réel du test vélo (ordre 8ac5575438f6) : Gemini et Qwen coupés à
    exactement 4 000 caractères, HTML assemblé incomplet/cassé."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        home = Path(self.tmp.name)
        self.settings = Settings(home / "settings.json")
        self.keys = SecretStore(home / "keys.json")
        self.milo = Milo(self.settings, self.keys, FakeBrain(FREE_MODELS), home)
        project = self.milo.create("Un petit jeu de vélo en un seul fichier HTML")
        self.pid = project["id"]
        code = [t for t in project["tasks"] if t["type"] == "code"][0]
        self.tid = code["id"]
        self.milo.set_task_channel(self.pid, self.tid, "page", "qwen")
        complete_dependencies(self.milo, self.pid, self.tid)
        self.milo.edge_token(create=True)

    def tearDown(self):
        threading.Event().wait(0.4)  # laisser finir un run en arrière-plan
        self.tmp.cleanup()

    def _fake_extension(self, replies):
        """Extension simulée : poll -> commande -> résultat, comme background.js.
        Profil identifié, comme la vraie extension : une commande n'est
        prise que par le profil destinataire."""
        self.milo.edge_poll(0, "profil-principal", "Profil principal")
        def run():
            for reply in replies:
                command = self.milo.edge_poll(5, "profil-principal", "Profil principal")
                assert command, "commande Edge attendue"
                self.milo.edge_result(command["id"],
                                      {"profile_id": "profil-principal",
                                       "profile_label": "Profil principal",
                                       **reply(command)})
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    def test_long_edge_result_recovered_whole_and_assembled(self):
        body = "\n".join(f"const ligne{i} = {i}; // code du jeu de vélo"
                         for i in range(400))
        html = ("```html\n<!DOCTYPE html><html><head><title>Vélo</title></head>"
                f"<body><canvas></canvas><script>{body}\n"
                "const FIN_DU_CODE = true;</script></body></html>\n```")
        self.assertGreater(len(html), 4000)
        self.milo.mark_task_sent(self.pid, self.tid)
        ext = self._fake_extension([lambda c: {"ok": True, "result": html}])
        out = self.milo.edge_fetch_task(self.pid, self.tid)
        ext.join(5)
        task = [t for t in out["project"]["tasks"] if t["id"] == self.tid][0]
        self.assertEqual(task["status"], "terminée")
        self.assertEqual(len(task["result"]), len(html.strip()))
        self.assertIn("FIN_DU_CODE", task["result"])
        # Statut distant : plus de plafond à 4 000, longueur annoncée.
        status = self.milo.order_status(self.pid)
        st = [t for t in status["tasks"] if t["title"] == task["title"]][0]
        self.assertEqual(len(st["result"]), len(html.strip()))
        self.assertEqual(st["result_chars"], len(html.strip()))
        self.assertFalse(st["result_truncated"])
        # Site final complet, fin du code présente.
        final = out["project"]["final"]
        self.assertNotIn("incomplet", final["status"])
        page = (Path(self.tmp.name) / "milo_projects" / self.pid
                / "resultat" / "index.html").read_text(encoding="utf-8")
        self.assertIn("FIN_DU_CODE", page)
        self.assertIn("</html>", page)

    def test_truncated_edge_result_refused_not_validated(self):
        self.milo.mark_task_sent(self.pid, self.tid)
        ext = self._fake_extension([lambda c: {
            "ok": True, "result": "x" * 5000, "truncated": True,
            "result_chars": 250000}])
        with self.assertRaisesRegex(ValueError, "trop longue, coupée"):
            self.milo.edge_fetch_task(self.pid, self.tid)
        ext.join(5)
        task = [t for t in self.milo.get(self.pid)["tasks"]
                if t["id"] == self.tid][0]
        self.assertNotEqual(task["status"], "terminée")
        self.assertEqual(task["result"], "")
        # Collage manuel trop long : refusé aussi, jamais tronqué en silence.
        with self.assertRaisesRegex(ValueError, "trop longue"):
            self.milo.submit_task_result(self.pid, self.tid, "y" * 1000001)
        # Extension : drapeau explicite au lieu d'un slice silencieux.
        content = (Path(__file__).resolve().parent.parent
                   / "web/extension/content.js").read_text(encoding="utf-8")
        self.assertIn("truncated: text.length > MAX", content)
        self.assertIn("const MAX = 1000000", content)

    def test_incomplete_html_warned_not_presented_as_complete_site(self):
        cut = ("```html\n<!DOCTYPE html><html><body><script>"
               "const PAL={ciel:\"#171034\", soleil:")
        project = self.milo.submit_task_result(self.pid, self.tid, cut)
        final = project["final"]
        self.assertEqual(final["status"], "assemblé (incomplet)")
        self.assertIn("HTML incomplet", final["message"])
        self.assertIn("pas jouable", final["message"])
        self.assertTrue(final["incomplete_html"])
        readme = (Path(self.tmp.name) / "milo_projects" / self.pid
                  / "resultat" / "LISEZ-MOI.md").read_text(encoding="utf-8")
        self.assertIn("HTML incomplet", readme)

    def test_preview_playable_like_claude_artifact(self):
        # Demande de Maxence : tester le jeu directement dans Milo, comme
        # un artefact Claude. Aperçu vivant = iframe sandboxée jouable,
        # bouton Jouer (focus clavier), Plein écran, Recharger, libellé
        # explicite, aucun overlay sur le jeu.
        ui = (Path(__file__).resolve().parent.parent
              / "ui/milo.tsx").read_text(encoding="utf-8")
        for label in ("▶ Jouer", "Plein écran", "Recharger",
                      "Clique dans le jeu pour jouer",
                      'sandbox="allow-scripts"', "tabIndex={0}",
                      "game.current?.focus()"):
            self.assertIn(label, ui)
        css = (Path(__file__).resolve().parent.parent
               / "web/app.css").read_text(encoding="utf-8")
        self.assertNotIn("pointer-events: none", css.split(".milo-browser-frame")[1].split("}")[0])

    def test_version_198(self):
        from jarvis_core import __version__
        self.assertEqual(__version__, "1.9.11")
        manifest = json.loads((Path(__file__).resolve().parent.parent
                               / "web/extension/manifest.json")
                              .read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "1.9.11")


class MiloPausedProvider198Test(unittest.TestCase):
    """1.9.8 : pause par IA. Plus de tokens Claude -> zéro tâche Claude,
    ni API ni Page Edge ; cadrage/revue réattribués en gratuit."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = Settings(home / "settings.json")
        self.milo = Milo(self.settings, SecretStore(home / "keys.json"),
                         FakeBrain(FREE_MODELS), home)
        self.milo.edge_token(create=True)
        self.milo.edge_poll(0)
        self.assertTrue(self.milo.edge_status()["connected"])

    def tearDown(self):
        self.tmp.cleanup()

    IDEA = ("Crée une application complète avec interface design, image de logo, "
            "rédige la documentation et le code, architecture complexe et revue critique")

    def _assert_no_claude(self, plan):
        self.assertEqual(plan["paused_providers"], ["anthropic"])
        self.assertEqual(plan["estimate_usd"], 0.0)
        for t in plan["tasks"]:
            self.assertNotEqual(t["provider"], "anthropic", t)
            self.assertTrue(all(c["provider"] != "anthropic" for c in t["candidates"]), t)
            self.assertIn("Claude en pause", t["why"])
        by_type = {t["type"]: t for t in plan["tasks"]}
        # Cadrage et revue réattribués (local ou gratuite), jamais Claude.
        for type_ in ("architecture", "review"):
            self.assertIn(by_type[type_]["provider"],
                          ("ollama", "gemini", "qwen", "openai"))

    def test_setting_pause_claude(self):
        self.settings.update({"milo_paused_providers": ["anthropic"]})
        self._assert_no_claude(self.milo.plan(self.IDEA))

    def test_sans_claude_in_idea(self):
        self._assert_no_claude(self.milo.plan(
            "Test via Edge sans Claude (pas de tokens) : " + self.IDEA))
        self._assert_no_claude(self.milo.plan(
            "Je n'ai plus de tokens Claude, " + self.IDEA))
        # Sans la phrase et sans réglage, Claude reste disponible via Edge.
        plan = self.milo.plan(self.IDEA)
        self.assertEqual(plan["paused_providers"], [])
        self.assertTrue(any(t["provider"] == "anthropic" for t in plan["tasks"]))

    def test_ui_pause_toggle(self):
        root = Path(__file__).resolve().parent.parent
        panels = (root / "ui/panels.tsx").read_text(encoding="utf-8")
        self.assertIn("Mettre ${label} en pause", panels)
        self.assertIn("milo_paused_providers", panels)
        self.assertIn("sans Claude", panels)


class MiloFinalGame198Test(unittest.TestCase):
    """1.9.8 « le jeu ne se lance pas » : site final = HTML code seul et
    intact ; page cassée signalée + Réparer, pas d'aperçu blanc."""

    GAME = ("<!DOCTYPE html>\n<html lang=\"fr\"><head><meta charset=\"utf-8\">"
            "<title>Vélo</title><style>body{margin:0}canvas{display:block}</style></head>"
            "<body><canvas id=\"c\"></canvas><script>"
            "const cv=document.getElementById('c');let x=0;"
            "addEventListener('keydown',e=>{if(e.key==='ArrowRight')x+=5;});"
            "function boucle(){cv.getContext('2d').fillRect(x,10,20,20);"
            "requestAnimationFrame(boucle);}boucle();"
            "</script></body></html>")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = Settings(home / "settings.json")
        self.milo = Milo(self.settings, SecretStore(home / "keys.json"),
                         FakeBrain(FREE_MODELS), home)

    def tearDown(self):
        self.tmp.cleanup()

    def _project(self, game):
        project = self.milo.create("Un jeu de vélo jouable")
        pieces = [("design", "openai", "Direction artistique VELOX, rendu immersif, "
                   "palette coucher de soleil, caméra fluide et animations soignées."),
                  ("image", "gemini", "Ambiance ligne claire, cycliste de profil, "
                   "casque blanc, maillot turquoise, fond transparent uni."),
                  ("code", "qwen", game)]
        project["tasks"] = [dict(project["tasks"][0], id=f"t{i}", type=type_,
                                 provider=pid, channel="page", status="terminée",
                                 result=result, depends_on=[])
                            for i, (type_, pid, result) in enumerate(pieces)]
        self.milo._save(project)
        return project

    def test_final_site_is_code_html_intact(self):
        project = self._project(self.GAME)
        done = self.milo.run(project["id"])
        page = (self.milo.dir / project["id"] / "resultat" / "index.html") \
            .read_text(encoding="utf-8")
        self.assertEqual(page, self.GAME)  # intact, aucun mélange
        self.assertNotIn("VELOX", page)
        self.assertEqual(done["final"]["broken_html"], [])
        morceaux = (self.milo.dir / project["id"] / "resultat" / "morceaux.md") \
            .read_text(encoding="utf-8")
        self.assertIn("VELOX", morceaux)

    def test_broken_page_signaled_and_repair(self):
        broken_game = self.GAME.replace("boucle();", "boucle(;")
        project = self._project(broken_game)
        done = self.milo.run(project["id"])
        self.assertEqual(done["final"]["status"], "assemblé (cassé)")
        self.assertTrue(done["final"]["broken_html"])
        self.assertIn("Réparer", done["final"]["message"])
        repaired = self.milo.repair_final(project["id"])
        task = repaired["tasks"][-1]
        self.assertEqual(task["title"], "Réparation du code (page finale cassée)")
        self.assertEqual((task["provider"], task["channel"]), ("qwen", "page"))
        self.assertEqual(task["status"], "à envoyer")
        self.assertIn("boucle(;", task["brief"])

    def test_validate_and_sandbox_inline_scripts(self):
        from jarvis_core.milo import validate_html_page
        self.assertEqual(validate_html_page(self.GAME), [])
        self.assertTrue(validate_html_page(
            self.GAME.replace("</html>", "")))
        self.assertTrue(validate_html_page(
            '<html><body><script src="https://exemple.com/jeu.js"></script>'
            "</body></html>"))
        root = Path(__file__).resolve().parent.parent
        artifacts = (root / "jarvis_core/artifacts.py").read_text(encoding="utf-8")
        self.assertIn("script-src 'unsafe-inline'", artifacts)
        ui = (root / "ui/milo.tsx").read_text(encoding="utf-8")
        self.assertIn("repair-final", ui)
        self.assertIn(">Réparer</button>", ui)


class MiloStorageShim199Test(unittest.TestCase):
    """1.9.9 : jeu qui fait localStorage.getItem au démarrage (test vélo,
    ordre 8ac5575438f6). Aperçu sandbox origine opaque : l'accès natif lève
    SecurityError avant l'enregistrement des handlers, le bouton Jouer ne
    répond pas. Le document servi doit contenir le shim mémoire AVANT tout
    script du jeu, sandbox inchangée."""

    GAME = """<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<title>Vélo au Soleil Couchant</title></head><body>
<button id="btnJouer">PARTIR AU COUCHANT</button>
<script>
var record = localStorage.getItem("veloCouchantRecord");
sessionStorage.setItem("vu", "1");
document.cookie = "parties=1";
document.getElementById("btnJouer").addEventListener("click", function(){
  localStorage.setItem("veloCouchantRecord", "42");
});
</script></body></html>"""

    def test_shim_injected_before_game_script(self):
        from jarvis_core.artifacts import inject_storage_shim, STORAGE_SHIM_MARKER
        served = inject_storage_shim(self.GAME)
        self.assertIn(STORAGE_SHIM_MARKER, served)
        self.assertLess(served.index(STORAGE_SHIM_MARKER),
                        served.index("veloCouchantRecord"))
        self.assertLess(served.index(STORAGE_SHIM_MARKER),
                        served.index("btnJouer\").addEventListener"))
        for api in ("getItem", "setItem", "removeItem", "clear", "key",
                    "length", "sessionStorage", "document, 'cookie'"):
            self.assertIn(api, served)
        # Pas de double injection, fragment sans <head> géré.
        self.assertEqual(inject_storage_shim(served), served)
        frag = inject_storage_shim("<script>localStorage.getItem('x')</script>")
        self.assertLess(frag.index(STORAGE_SHIM_MARKER),
                        frag.index("localStorage.getItem"))

    def test_sandbox_route_serves_shim_sandbox_unchanged(self):
        from jarvis_core.server import App, serve
        tmp = tempfile.TemporaryDirectory()
        app = App(Path(tmp.name), {})
        try:
            project = app.milo.create("Un jeu de vélo")
            project["tasks"][0]["result"] = f"```html\n{self.GAME}\n```"
            project["tasks"][0]["status"] = "terminée"
            app.milo._save(project)
            httpd = serve(app, 0)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(
                base + f"/api/milo/projects/{project['id']}",
                headers={"X-Milo-Token": app.token})
            with op.open(req, timeout=20) as r:
                url = json.loads(r.read())["html_previews"][0]["url"]
            with op.open(base + url, timeout=20) as r:
                csp, body = r.headers["Content-Security-Policy"], r.read().decode()
            self.assertIn("sandbox allow-scripts", csp)
            self.assertNotIn("allow-same-origin", csp)
            self.assertIn("connect-src 'none'", csp)
            self.assertLess(body.index("data-milo-storage-shim"),
                            body.index("veloCouchantRecord"))
            httpd.shutdown()
            httpd.server_close()
        finally:
            app.close()
            tmp.cleanup()

    def test_version_199(self):
        from jarvis_core import __version__
        self.assertEqual(__version__, "1.9.11")
        root = Path(__file__).resolve().parent.parent
        manifest = json.loads((root / "web/extension/manifest.json")
                              .read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "1.9.11")

class MiloLocalRepair1910Test(unittest.TestCase):
    """1.9.10 : Milo répare tout seul en local d'abord (demande de
    Maxence), sans redonner le code aux IA externes. Cas réel : jeu
    vélo Qwen, RYON au lieu de RAYON -> écran bleu."""

    GAME = ("<!DOCTYPE html>\n<html lang=\"fr\"><head><meta charset=\"utf-8\">"
            "<title>Vélo</title></head><body><canvas id=\"c\"></canvas>"
            "<button id=\"btnJouer\">PARTIR AU COUCHANT</button><script>"
            "const RAYON=13;let x=0;"
            "function boucle(){x+=RYON;requestAnimationFrame(boucle);}"
            "document.getElementById('btnJouer')"
            ".addEventListener('click',boucle);"
            "</script></body></html>")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = Settings(home / "settings.json")
        self.brain = FakeBrain(FREE_MODELS)
        self.milo = Milo(self.settings, SecretStore(home / "keys.json"),
                         self.brain, home)

    def tearDown(self):
        self.tmp.cleanup()

    def _project(self, game):
        project = self.milo.create("Un jeu de vélo jouable, sans Claude")
        project["tasks"] = [dict(project["tasks"][0], id="t0", type="code",
                                 provider="qwen", channel="page",
                                 status="terminée", result=game,
                                 depends_on=[])]
        self.milo._save(project)
        return project

    def test_ryon_detected_and_repaired_locally_at_assembly(self):
        from jarvis_core.milo import find_js_typos, validate_html_page
        self.assertEqual(find_js_typos(self.GAME), [("RYON", "RAYON")])
        self.assertTrue(any("RYON" in p for p in validate_html_page(self.GAME)))
        project = self._project(self.GAME)
        done = self.milo.run(project["id"])
        page = (self.milo.dir / project["id"] / "resultat" / "index.html") \
            .read_text(encoding="utf-8")
        self.assertIn("x+=RAYON", page)
        self.assertNotIn("RYON;", page.replace("RAYON", ""))
        self.assertEqual(validate_html_page(page), [])
        self.assertEqual(done["final"]["broken_html"], [])
        self.assertTrue(any("RYON → RAYON" in f
                            for f in done["final"]["local_repairs"]))
        self.assertIn("réparé tout seul", done["final"]["message"])
        # Aucune tâche de réparation externe créée, aucun appel externe.
        self.assertFalse(any("Réparation" in t["title"] for t in done["tasks"]))

    def test_repair_button_local_first_no_edge_task(self):
        project = self._project(self.GAME)
        # Ancien final non signalé cassé (avant détection RYON).
        ws = self.milo.dir / project["id"] / "resultat"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "index.html").write_text(self.GAME, encoding="utf-8")
        project["final"] = {"status": "assemblé", "kind": "site",
                            "path": "resultat/index.html",
                            "preview_path": "resultat/index.html",
                            "broken_html": [], "repair_task_id": "t0"}
        self.milo._save(project)
        before = len(self.milo.get(project["id"])["tasks"])
        repaired = self.milo.repair_final(project["id"])
        self.assertEqual(len(repaired["tasks"]), before)  # pas de tâche Edge
        self.assertIn("réparé tout seul", repaired["final"]["message"])
        self.assertIn("x+=RAYON",
                      (ws / "index.html").read_text(encoding="utf-8"))

    def test_unrepairable_locally_falls_back_to_edge(self):
        broken = self.GAME.replace("x+=RYON;", "x+=RAYON(;")
        project = self._project(broken)
        done = self.milo.run(project["id"])
        self.assertEqual(done["final"]["status"], "assemblé (cassé)")
        self.assertIn("essayé de réparer tout seul", done["final"]["message"])
        repaired = self.milo.repair_final(project["id"])
        task = repaired["tasks"][-1]
        self.assertEqual(task["title"], "Réparation du code (page finale cassée)")
        self.assertEqual((task["provider"], task["channel"]), ("qwen", "page"))
        self.assertIn("essayé de réparer tout seul", task["brief"])

    def test_preview_runtime_error_reported(self):
        from jarvis_core.artifacts import inject_storage_shim
        served = inject_storage_shim(self.GAME)
        self.assertIn("milo-preview-error", served)
        self.assertLess(served.index("milo-preview-error"),
                        served.index("btnJouer"))
        root = Path(__file__).resolve().parent.parent
        ui = (root / "ui/milo.tsx").read_text(encoding="utf-8")
        self.assertIn("milo-preview-error", ui)
        self.assertIn("Erreur dans le jeu", ui)
        self.assertIn("contentWindow", ui)

    def test_small_repair_in_chat_no_edge_tasks(self):
        # Précision de Maxence : les toutes petites réparations doivent
        # être faites par Milo tout seul. Constat réel : « RYON→RAYON »
        # envoyé dans le chat du projet créait 5 nouvelles tâches Edge.
        project = self._project(self.GAME)
        ws = self.milo.dir / project["id"] / "resultat"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "index.html").write_text(self.GAME, encoding="utf-8")
        proj = self.milo.get(project["id"])
        proj["final"] = {"status": "assemblé", "kind": "site",
                         "path": "resultat/index.html",
                         "preview_path": "resultat/index.html",
                         "broken_html": [], "message": "x", "signature": "sig"}
        self.milo._save(proj)
        before = len(self.milo.get(project["id"])["tasks"])
        out = self.milo.chat_message(project["id"],
                                     "Corrige la faute : RYON→RAYON",
                                     launch=False)
        self.assertEqual(len(out["tasks"]), before)  # zéro tâche créée
        self.assertIn("tout seul en local", out["chat"][-1]["text"])
        self.assertIn("Aucune tâche Edge", out["chat"][-1]["text"])
        self.assertIn("x+=RAYON", (ws / "index.html").read_text(encoding="utf-8"))

    def test_repair_request_in_chat_local(self):
        project = self._project(self.GAME)
        ws = self.milo.dir / project["id"] / "resultat"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "index.html").write_text(self.GAME, encoding="utf-8")
        proj = self.milo.get(project["id"])
        proj["final"] = {"status": "assemblé (cassé)", "kind": "site",
                         "path": "resultat/index.html",
                         "preview_path": "resultat/index.html",
                         "broken_html": ["RYON"], "message": "x",
                         "signature": "sig"}
        self.milo._save(proj)
        before = len(self.milo.get(project["id"])["tasks"])
        out = self.milo.chat_message(
            project["id"], "Le jeu ne se lance pas, écran bleu, répare-le",
            launch=False)
        self.assertEqual(len(out["tasks"]), before)
        self.assertIn("x+=RAYON", (ws / "index.html").read_text(encoding="utf-8"))

    def test_version_1910(self):
        from jarvis_core import __version__
        self.assertEqual(__version__, "1.9.11")
        root = Path(__file__).resolve().parent.parent
        manifest = json.loads((root / "web/extension/manifest.json")
                              .read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "1.9.11")


class MiloLatestCodeAndEdgeGuardTest(unittest.TestCase):
    """Correctifs : résultat final = tâche code la plus récente (une
    réparation courte remplace l'ancien code cassé plus long) et
    tâches Edge non envoyables avant dépendances terminées, pause et
    dépendances revérifiées au clic Envoyer/Récupérer (backend)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = Settings(home / "settings.json")  # mode gratuit
        self.keys = SecretStore(home / "keys.json")
        self.brain = FakeBrain(FREE_MODELS)
        self.milo = Milo(self.settings, self.keys, self.brain, home)
        self.milo.edge_token(create=True)
        self.milo.edge_poll(0, "profil-principal", "Profil principal")
        self.assertTrue(self.milo.edge_status()["connected"])

    def tearDown(self):
        self.tmp.cleanup()

    def _fake_extension(self, replies):
        def run():
            for reply in replies:
                command = self.milo.edge_poll(5, "profil-principal", "Profil principal")
                assert command, "commande Edge attendue"
                self.milo.edge_result(command["id"], {"profile_id": "profil-principal", **reply(command)})
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    @staticmethod
    def _page(marker, padding=0):
        return ("<!DOCTYPE html>\n<html lang=\"fr\"><head><meta charset=\"utf-8\">"
                f"<title>{marker}</title></head><body><p>{marker}</p>"
                + ("<!-- " + "x" * padding + " -->" if padding else "")
                + "<script>const ok = true;</script></body></html>")

    def test_shorter_recent_repair_replaces_longer_old_code(self):
        project = self.milo.create("Un jeu de vélo jouable")
        base = project["tasks"][0]
        old = dict(base, id="code-ancien", type="code", provider="qwen",
                   channel="page", status="terminée", depends_on=[],
                   completed_at=100.0,
                   result=self._page("ANCIEN_CODE_CASSE", padding=20000))
        repair = dict(base, id="repair-recent", type="code", provider="qwen",
                      channel="page", status="terminée", depends_on=[],
                      completed_at=200.0,
                      title="Réparation du code (page finale cassée)",
                      result=self._page("REPARATION_COURTE"))
        self.assertLess(len(repair["result"]), len(old["result"]))
        # Réparation d'abord dans la liste : c'est sa récence qui gagne,
        # pas sa place ni sa longueur.
        project["tasks"] = [repair, old]
        self.milo._save(project)
        done = self.milo.run(project["id"])
        page = (self.milo.dir / project["id"] / "resultat" / "index.html") \
            .read_text(encoding="utf-8")
        self.assertIn("REPARATION_COURTE", page)
        self.assertNotIn("ANCIEN_CODE_CASSE", page)
        self.assertTrue(done["final"]["status"].startswith("assemblé"))
        self.assertNotIn("cassé", done["final"]["status"])
        # Re-soumettre l'ancienne tâche la rend la plus récente :
        # son nouveau résultat redevient le final.
        out = self.milo.submit_task_result(
            project["id"], "code-ancien", self._page("NOUVELLE_VERSION"))
        page = (self.milo.dir / project["id"] / "resultat" / "index.html") \
            .read_text(encoding="utf-8")
        self.assertIn("NOUVELLE_VERSION", page)
        self.assertNotIn("REPARATION_COURTE", page)
        task = [t for t in out["tasks"] if t["id"] == "code-ancien"][0]
        self.assertGreater(task["completed_at"], 200.0)

    def test_edge_send_fetch_blocked_until_dependencies_done(self):
        project = self.milo.create("Crée une application de suivi")
        review = [t for t in project["tasks"] if t["type"] == "review"][0]
        self.assertEqual((review["provider"], review["channel"]),
                         ("anthropic", "page"))
        self.assertTrue(review["depends_on"])
        for action in (lambda: self.milo.edge_send_task(project["id"], review["id"]),
                       lambda: self.milo.edge_fetch_task(project["id"], review["id"]),
                       lambda: self.milo.prepare_task(project["id"], review["id"]),
                       lambda: self.milo.mark_task_sent(project["id"], review["id"])):
            with self.assertRaisesRegex(ValueError, "Pas encore.*attend d'abord"):
                action()
        # Aucune commande Edge créée, aucun envoi automatique.
        self.assertEqual(self.milo._edge_queue, [])
        task = [t for t in self.milo.get(project["id"])["tasks"]
                if t["id"] == review["id"]][0]
        self.assertNotEqual(task["manual_status"],
                            "en attente de ton clic Envoyer dans Edge")
        # Dépendances terminées : l'envoi redevient possible.
        complete_dependencies(self.milo, project["id"], review["id"])
        ext = self._fake_extension([
            lambda c: {"ok": True, "tab_url": "https://claude.ai/chat/x",
                       "tab_id": 3, "message": "rempli"}])
        out = self.milo.edge_send_task(project["id"], review["id"])
        ext.join(5)
        self.assertIn("en attente de ton clic Envoyer dans Edge", out["message"])

    def test_edge_pause_rechecked_at_send_and_fetch(self):
        project = self.milo.create("Crée une application de suivi")
        review = [t for t in project["tasks"] if t["type"] == "review"][0]
        complete_dependencies(self.milo, project["id"], review["id"])
        # Pause activée après la planification : Envoyer refusé.
        self.settings.update({"milo_paused_providers": ["anthropic"]})
        with self.assertRaisesRegex(ValueError, "Claude est en pause"):
            self.milo.edge_send_task(project["id"], review["id"])
        with self.assertRaisesRegex(ValueError, "en pause"):
            self.milo.set_task_channel(project["id"], review["id"],
                                       "page", "anthropic")
        self.assertEqual(self.milo._edge_queue, [])
        # Réactivée : envoi OK. Pause remise avant Récupérer : refusé.
        self.settings.update({"milo_paused_providers": []})
        ext = self._fake_extension([
            lambda c: {"ok": True, "tab_url": "https://claude.ai/chat/x",
                       "tab_id": 3, "message": "rempli"}])
        self.milo.edge_send_task(project["id"], review["id"])
        ext.join(5)
        self.settings.update({"milo_paused_providers": ["claude"]})  # alias
        with self.assertRaisesRegex(ValueError, "Claude est en pause"):
            self.milo.edge_fetch_task(project["id"], review["id"])
        self.assertEqual(self.milo._edge_queue, [])
        # Pause propre au projet (« sans Claude ») : refusé aussi.
        self.settings.update({"milo_paused_providers": []})
        proj = self.milo.get(project["id"])
        proj["paused_providers"] = ["anthropic"]
        self.milo._save(proj)
        with self.assertRaisesRegex(ValueError, "Claude est en pause"):
            self.milo.edge_fetch_task(project["id"], review["id"])
        self.assertEqual(self.milo._edge_queue, [])

    def test_edge_pages_disabled_in_free_mode_rechecked(self):
        project = self.milo.create("Crée une application de suivi")
        review = [t for t in project["tasks"] if t["type"] == "review"][0]
        complete_dependencies(self.milo, project["id"], review["id"])
        self.settings.update({"milo_edge_pages_free": False})
        with self.assertRaisesRegex(ValueError, "pages Edge désactivées"):
            self.milo.edge_send_task(project["id"], review["id"])
        self.assertEqual(self.milo._edge_queue, [])
        # Le secours copier/coller reste possible, lui.
        prep = self.milo.prepare_task(project["id"], review["id"])
        self.assertIn("application de suivi", prep["prompt"])

    def test_assembly_helper_and_local_planner_respect_pause(self):
        project = self.milo.create("Un petit site")
        calls = []

        def complete(ref, system, messages, max_tokens=8000):
            calls.append(ref)
            return self._page("ASSEMBLE")

        self.settings.update({"milo_paused_providers": ["ollama", "gemini"]})
        doc, who = self.milo._assembly_agent_html(
            project, ["<p>fragment</p>"], complete)
        self.assertIn("ASSEMBLE", doc)
        self.assertTrue(calls and all(c.startswith("qwen:qwen-")
                                      and ("flash" in c or "turbo" in c)
                                      for c in calls), calls)
        self.assertEqual(self.milo._local_ref(), "")  # chef local sans token
        plan = self.milo.plan("Crée une application de suivi")
        self.assertIn("règles locales", plan["planner"])
        # Tout le gratuit en pause : l'aide à l'assemblage n'appelle rien.
        self.settings.update(
            {"milo_paused_providers": ["ollama", "gemini", "qwen"]})
        calls.clear()
        doc, who = self.milo._assembly_agent_html(
            project, ["<p>fragment</p>"], complete)
        self.assertEqual((doc, who, calls), ("", "", []))


class MiloAuditEdgeAgentsZipTest(unittest.TestCase):
    """Correctifs audit : Edge (envoi manuel d'abord, bon profil, dernier
    bloc stable, pas de bout de prompt), agents packs WAX (URL requise,
    confirmation liée, jamais d'ouverture auto ni de diamants), import
    ZIP (rien tronqué/écrasé en silence, contexte IA suffisant)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.home = home
        self.settings = Settings(home / "settings.json")
        self.keys = SecretStore(home / "keys.json")
        self.milo = Milo(self.settings, self.keys, FakeBrain(FREE_MODELS), home)
        self.milo.edge_token(create=True)
        project = self.milo.create("Crée une application de suivi")
        self.pid = project["id"]
        review = [t for t in project["tasks"] if t["type"] == "review"][0]
        self.tid = review["id"]
        # Dépendances terminées : ces tests visent Edge, pas le verrou
        # « pas avant les dépendances » (testé dans l'autre classe).
        for t in project["tasks"]:
            if t["id"] != self.tid:
                t["status"] = "terminée"; t["result"] = "fait"
        self.milo._save(project)
        self.milo.set_task_channel(self.pid, self.tid, "page", "anthropic")

    def tearDown(self):
        self.tmp.cleanup()

    def _task(self):
        return [t for t in self.milo.get(self.pid)["tasks"] if t["id"] == self.tid][0]

    def _ext(self, replies, profile="profil-principal", label="Profil principal"):
        self.milo.edge_poll(0, profile, label)
        def run():
            for reply in replies:
                command = self.milo.edge_poll(5, profile, label)
                assert command, "commande Edge attendue"
                self.milo.edge_result(command["id"],
                                      {"profile_id": profile, "profile_label": label,
                                       **reply(command)})
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    # ---------------------------------------------------------- Edge
    def test_fetch_forbidden_before_manual_send_no_command_queued(self):
        self.milo.edge_poll(0, "profil-principal", "Profil principal")
        with self.assertRaisesRegex(ValueError, "Pas encore envoyé"):
            self.milo.edge_fetch_task(self.pid, self.tid)
        self.assertEqual(self.milo._edge_queue, [])  # Edge même pas lu
        self.assertNotEqual(self._task()["status"], "terminée")
        # Rempli mais pas envoyé : toujours interdit.
        ext = self._ext([lambda c: {"ok": True, "tab_id": 3,
                                    "tab_url": "https://claude.ai/chat/x",
                                    "message": "rempli"}])
        self.milo.edge_send_task(self.pid, self.tid)
        ext.join(5)
        with self.assertRaisesRegex(ValueError, "Pas encore envoyé"):
            self.milo.edge_fetch_task(self.pid, self.tid)
        self.assertEqual(self.milo._edge_queue, [])
        self.assertFalse(self._task().get("result"))

    def test_principal_never_goes_to_secondary_profile(self):
        self.milo.edge_poll(0, "profil-principal", "Profil principal")
        self.milo.edge_poll(0, "profil-secondaire", "Claude secondaire")
        self.milo.add_ai_account("anthropic", "Claude secondaire", "profil-secondaire")
        # Principal non relié + un 3e profil ouvert : ambigu, refus net.
        self.milo.edge_poll(0, "profil-troisieme", "Autre profil")
        with self.assertRaisesRegex(ValueError, "Plusieurs profils Edge"):
            self.milo.edge_send_task(self.pid, self.tid, "anthropic-principal")
        self.assertEqual(self.milo._edge_queue, [])
        # Principal relié à son profil : le secondaire ne prend rien.
        self.milo.update_ai_account("anthropic-principal", profile_id="profil-principal")
        seen = {}
        def secondary():
            seen["secondary"] = self.milo.edge_poll(1, "profil-secondaire",
                                                    "Claude secondaire")
        t = threading.Thread(target=secondary, daemon=True); t.start()
        ext = self._ext([lambda c: {"ok": True, "tab_id": 5,
                                    "tab_url": "https://claude.ai/chat/p",
                                    "message": "rempli"}])
        out = self.milo.edge_send_task(self.pid, self.tid, "anthropic-principal")
        ext.join(5); t.join(5)
        self.assertIsNone(seen["secondary"])
        self.assertEqual(self._task()["edge_profile_id"], "profil-principal")
        self.assertIn("Claude principal", out["message"])

    def test_only_secondary_open_principal_refused(self):
        home2 = self.home / "autre"
        home2.mkdir(parents=True)
        milo2 = Milo(Settings(home2 / "settings.json"),
                     SecretStore(home2 / "keys.json"),
                     FakeBrain(FREE_MODELS), home2)
        milo2.edge_token(create=True)
        milo2.edge_poll(0, "profil-secondaire", "Claude secondaire")
        milo2.add_ai_account("anthropic", "Claude secondaire", "profil-secondaire")
        project = milo2.create("Crée une application de suivi")
        review = [t for t in project["tasks"] if t["type"] == "review"][0]
        for t in project["tasks"]:
            if t["id"] != review["id"]:
                t["status"] = "terminée"; t["result"] = "fait"
        milo2._save(project)
        milo2.set_task_channel(project["id"], review["id"], "page", "anthropic")
        with self.assertRaisesRegex(ValueError, "pas celui de"):
            milo2.edge_send_task(project["id"], review["id"], "anthropic-principal")
        self.assertEqual(milo2._edge_queue, [])
        acc = [a for a in milo2.ai_accounts() if a["id"] == "anthropic-principal"][0]
        self.assertFalse(acc["connected"])

    def test_result_from_wrong_profile_never_validates(self):
        ext = self._ext([lambda c: {"ok": True, "tab_id": 3,
                                    "tab_url": "https://claude.ai/chat/x",
                                    "message": "rempli"}])
        self.milo.edge_send_task(self.pid, self.tid)
        ext.join(5)
        self.milo.mark_task_sent(self.pid, self.tid)
        # La réponse arrive du profil secondaire : refusée, tâche non terminée.
        def wrong():
            command = self.milo.edge_poll(5, "profil-principal", "Profil principal")
            self.milo.edge_result(command["id"], {
                "ok": True, "profile_id": "profil-secondaire",
                "result": "Réponse du mauvais compte, longue et complète. " * 20})
        t = threading.Thread(target=wrong, daemon=True); t.start()
        with self.assertRaisesRegex(ValueError, "autre profil Edge"):
            self.milo.edge_fetch_task(self.pid, self.tid)
        t.join(5)
        self.assertNotEqual(self._task()["status"], "terminée")
        self.assertFalse(self._task().get("result"))

    def test_prompt_echo_refused(self):
        self.milo.mark_task_sent(self.pid, self.tid)
        ext = self._ext([lambda c: {"ok": True, "result": c["prompt"][:600]}])
        with self.assertRaisesRegex(ValueError, "bout du prompt"):
            self.milo.edge_fetch_task(self.pid, self.tid)
        ext.join(5)
        self.assertNotEqual(self._task()["status"], "terminée")

    def test_extension_last_block_stable_no_fallback(self):
        root = Path(__file__).resolve().parent.parent
        content = (root / "web/extension/content.js").read_text(encoding="utf-8")
        self.assertIn("els[els.length - 1]", content)       # dernier bloc seulement
        self.assertNotIn("slice(-3)", content)              # pas le plus long des 3
        self.assertIn("!isStable", content)                 # stabilité obligatoire
        self.assertIn("texte pas stable", content)
        self.assertNotIn('querySelectorAll("p, pre, li")', content)  # aucun repli
        self.assertIn("encore dans la zone de saisie", content)
        self.assertNotIn(".click()", content)               # jamais d'envoi auto
        background = (root / "web/extension/background.js").read_text(encoding="utf-8")
        self.assertIn("target_profile_id !== cfg.profileId", background)
        self.assertIn('command.action === "fetch"', background)

    # ---------------------------------------------------------- agents WAX
    def test_game_packs_url_required(self):
        for action in ({"type": "game_packs"}, {"type": "game_packs", "url": ""},
                       {"type": "open_page", "url": ""}):
            with self.assertRaisesRegex(ValueError, "adresse"):
                self.milo.create_agent("Packs WAX", {"kind": "interval",
                                                     "interval_minutes": 60}, action)
        self.assertEqual(self.milo.agents_view()["agents"], [])

    def test_due_packs_never_auto_open_confirmation_bound_single_use(self):
        agent = self.milo.create_agent(
            "Packs WAX", {"kind": "interval", "interval_minutes": 60},
            {"type": "game_packs", "url": "https://jeu.example/packs"})
        agents = self.milo._agents(); agents[0]["next_run"] = 1
        self.milo._save_agents(agents)
        out = self.milo.run_due_agents(now=2000000000)
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0]["awaiting_confirmation"])
        self.assertEqual(out[0]["open_url"], "")  # rien ouvert tout seul
        cid = out[0]["confirmation_id"]
        self.assertTrue(cid)
        # Mauvaise confirmation : rien ne s'ouvre, nouvelle demande.
        out2 = self.milo.run_agent(agent["id"], confirm=True,
                                   confirmation_id="mauvaise", now=2000000100)
        self.assertEqual(out2["open_url"], "")
        self.assertTrue(out2["awaiting_confirmation"])
        self.assertNotEqual(out2["confirmation_id"], cid)
        # Bonne confirmation : page ouverte, aucun diamant dépensé par Milo.
        out3 = self.milo.run_agent(agent["id"], confirm=True,
                                   confirmation_id=out2["confirmation_id"],
                                   now=2000000200)
        self.assertEqual(out3["open_url"], "https://jeu.example/packs")
        self.assertIn("aucun diamant", out3["message"])
        # Même confirmation réutilisée : refusée, rien ne se rouvre.
        out4 = self.milo.run_agent(agent["id"], confirm=True,
                                   confirmation_id=out2["confirmation_id"],
                                   now=2000000300)
        self.assertEqual(out4["open_url"], "")
        self.assertTrue(out4["awaiting_confirmation"])

    def test_confirmation_expired_and_other_agent(self):
        a = self.milo.create_agent("Packs A", {"kind": "manual"},
                                   {"type": "game_packs", "url": "https://jeu.example/a"})
        b = self.milo.create_agent("Packs B", {"kind": "manual"},
                                   {"type": "game_packs", "url": "https://jeu.example/b"})
        out_a = self.milo.run_agent(a["id"], now=1000000)
        # La confirmation de A ne confirme pas B.
        out_b = self.milo.run_agent(b["id"], confirm=True,
                                    confirmation_id=out_a["confirmation_id"],
                                    now=1000010)
        self.assertEqual(out_b["open_url"], "")
        # Confirmation expirée (plus d'1 h) : Milo redemande, n'ouvre pas.
        out = self.milo.run_agent(a["id"], confirm=True,
                                  confirmation_id=out_a["confirmation_id"],
                                  now=1000000 + 7200)
        self.assertEqual(out["open_url"], "")
        self.assertTrue(out["awaiting_confirmation"])
        self.assertNotEqual(out["confirmation_id"], out_a["confirmation_id"])
        # Pause : la demande en cours est annulée.
        self.milo.set_agent_enabled(a["id"], False)
        saved = [x for x in self.milo.agents_view()["agents"] if x["id"] == a["id"]][0]
        self.assertFalse(saved["awaiting_confirmation"])
        self.assertEqual(saved["confirmation_id"], "")

    def test_legacy_packs_agent_without_url_or_flag_never_opens(self):
        self.milo._save_agents([
            {"id": "legacy1", "name": "Packs sans adresse", "enabled": True,
             "schedule": {"kind": "interval", "interval_minutes": 60},
             "action": {"type": "game_packs", "url": "", "irreversible": False},
             "next_run": 1, "log": []},
            {"id": "legacy2", "name": "Packs drapeau faux", "enabled": True,
             "schedule": {"kind": "interval", "interval_minutes": 60},
             "action": {"type": "game_packs", "url": "https://jeu.example/packs",
                        "irreversible": False},
             "next_run": 1, "log": []},
        ])
        out = self.milo.run_due_agents(now=2000000000)
        self.assertEqual([o["open_url"] for o in out], ["", ""])
        self.assertIn("adresse", out[0]["message"])
        self.assertTrue(out[1]["awaiting_confirmation"])  # packs = toujours confirmation

    # ---------------------------------------------------------- import ZIP
    def _zip_project(self, entries, title="Projet ZIP"):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for name, data in entries:
                z.writestr(name, data)
        data = base64.b64encode(buf.getvalue()).decode()
        return self.milo.import_project(
            title=title, filename="projet.zip",
            data_url=f"data:application/zip;base64,{data}")

    def test_zip_duplicates_deep_paths_nothing_overwritten(self):
        project = self._zip_project([
            ("a/b/c/d/e/f/g.txt", "contenu G"),
            ("a/b/c/d/e/f/h.txt", "contenu H"),
            ("app.js", "premier"),
            ("app.js", "deuxième"),
            ("App.JS", "troisième"),
            ("../evil.txt", "chemin piégé"),
            ("node_modules/x.js", "ignore"),
            ("index.html", "<!DOCTYPE html><html><body>Jeu</body></html>"),
        ])
        files = project["imported_files"]
        self.assertIn("a/b/c/d/e/f/g.txt", files)
        self.assertIn("a/b/c/d/e/f/h.txt", files)  # profondeur non tronquée
        self.assertEqual(len(files), len(set(f.lower() for f in files)))
        ws = self.milo.dir / project["id"] / "import"
        contents = {(ws / f).read_text(encoding="utf-8") for f in files}
        self.assertTrue({"premier", "deuxième", "troisième"} <= contents)
        warnings = " ".join(project["import_warnings"])
        self.assertIn("rien n'est écrasé", warnings)
        self.assertIn("ignoré", warnings)
        self.assertIn("simplifié", warnings)
        etat = (self.milo.dir / project["id"] / "ETAT-DU-PROJET.md").read_text(encoding="utf-8")
        self.assertIn("À savoir sur l'import", etat)

    def test_zip_more_than_500_files_not_truncated(self):
        project = self._zip_project(
            [(f"src/fichier-{i}.txt", f"contenu {i}") for i in range(600)])
        self.assertEqual(len(project["imported_files"]), 600)

    def test_zip_too_big_refused_nothing_imported(self):
        before = len(list(self.milo.dir.glob("*/project.json"))) \
            if list(self.milo.dir.glob("*/project.json")) else \
            len([p for p in self.milo.dir.iterdir() if p.is_dir()])
        with self.assertRaisesRegex(ValueError, "trop gros.*rien importé|rien importé"):
            self._zip_project([("gros.bin", b"0" * (11 * 1024 * 1024)),
                               ("index.html", "<html></html>")])
        after = len([p for p in self.milo.dir.iterdir() if p.is_dir()])
        self.assertEqual(before, after)  # aucun projet partiel créé
        # Nombre de fichiers et total : refus explicites aussi.
        self.milo._IMPORT_MAX_FILES = 3
        with self.assertRaisesRegex(ValueError, "Trop de fichiers"):
            self._zip_project([(f"f{i}.txt", "x") for i in range(4)])
        self.milo._IMPORT_MAX_FILES = 2000
        self.milo._IMPORT_MAX_TOTAL_BYTES = 100
        with self.assertRaisesRegex(ValueError, "trop gros"):
            self._zip_project([("a.txt", "x" * 200)])

    def test_import_context_sufficient_and_cuts_announced(self):
        code = "// début\n" + ("ligne de code du jeu\n" * 350) + "// FIN_DU_CODE_IMPORTANT\n"
        self.assertGreater(len(code), 6000)
        project = self._zip_project([
            ("README.md", "# Mon jeu\nTODO: finir le niveau 2"),
            ("app.js", code),
            ("index.html", "<!DOCTYPE html><html><body>Jeu</body></html>"),
        ])
        prompt = project["tasks"][0]["prompt"]
        self.assertIn("FIN_DU_CODE_IMPORTANT", prompt)   # contexte non tronqué à 6000
        self.assertIn("import/app.js", prompt)
        self.assertIn("TODO", prompt)
        self.assertGreater(len(project["import_context"]), 6000)
        # Fichier plus gros que le contexte par fichier : coupure annoncée.
        big = "x" * 20000 + "MARQUEUR_FIN"
        project2 = self._zip_project([("gros.js", big)], title="Gros fichier")
        self.assertIn("fichier coupé ici", project2["import_context"])
        self.assertNotIn("MARQUEUR_FIN", project2["import_context"])


class Milo1911RemainingAuditTest(unittest.TestCase):
    """1.9.11 suite : aperçu rechargé, watchdog, pont verrouillé,
    ZIP incohérent refusé avant écriture."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.milo = Milo(Settings(home / "settings.json"),
                         SecretStore(home / "keys.json"),
                         FakeBrain(FREE_MODELS), home)

    def tearDown(self):
        self.tmp.cleanup()

    def test_is_busy_when_project_running_or_edge_pending(self):
        self.assertFalse(self.milo.is_busy())
        self.milo._running.add("p1")
        self.assertTrue(self.milo.is_busy())
        self.milo._running.clear()
        self.milo._edge_pending["c1"] = {}
        self.assertTrue(self.milo.is_busy())

    def test_remote_bind_locked_to_localhost(self):
        from jarvis_core.milo import serve_remote
        for bind in ("0.0.0.0", "192.168.1.10", "100.64.0.1"):
            with self.assertRaisesRegex(ValueError, "127.0.0.1"):
                serve_remote(self.milo, bind, 18766)

    def test_preview_has_version_and_no_silent_truncation(self):
        project = self.milo.create("Un petit site")
        ws = self.milo._workspace(project["id"]) / "resultat"
        ws.mkdir(parents=True, exist_ok=True)
        page = "<!DOCTYPE html><html><body>" + "x" * 250000 + "</body></html>"
        (ws / "index.html").write_text(page, encoding="utf-8")
        sites = self.milo.html_previews(project, sign=lambda w: "sig")
        self.assertTrue(sites[0]["final"])
        self.assertEqual(len(sites[0]["content"]), len(page))  # pas coupé à 200000
        self.assertFalse(sites[0]["truncated"])
        self.assertIn("v=" + sites[0]["version"], sites[0]["url"])

    def test_zip_file_and_folder_conflict_refused(self):
        import io as _io, zipfile as _zf
        buf = _io.BytesIO()
        with _zf.ZipFile(buf, "w") as z:
            z.writestr("a", "fichier")
            z.writestr("a/b.txt", "dans le dossier a")
        with self.assertRaisesRegex(ValueError, "à la fois un fichier et un dossier"):
            self.milo._zip_files(buf.getvalue())
