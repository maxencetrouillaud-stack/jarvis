"""Tests du chat simple (0.9.0) et de la mémoire intelligente."""
import json
import sqlite3
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_core import Base, blob, make_app, run_chat, text_of  # noqa: E402
from jarvis_core import memory as mem  # noqa: E402
from jarvis_core.providers import ProviderError  # noqa: E402
from jarvis_core.server import serve  # noqa: E402

class ModelPicker(Base):
    def test_fallback_prefers_visible_providers(self):
        # Sélecteur simplifié (Ollama local + Gemini en secours) : sans modèle
        # par défaut, le repli choisit Ollama local plutôt que le premier venu.
        fa = self.fake("anthropic", lambda b: "ok")
        fo = self.fake("ollama", lambda b: "ok")
        app = make_app(self.tmp, {"anthropic": fa, "ollama": fo})
        self.assertEqual(app.settings.get("model_picker_providers"), ["ollama", "gemini"])
        cands, _, _ = app.brain.pick_model("auto", "Bonjour")
        self.assertTrue(cands[0].startswith("ollama:"), cands)
        # Un modèle par défaut masqué mais disponible continue de fonctionner.
        app.settings.update({"default_model": "anthropic:modele-a"})
        cands, _, _ = app.brain.pick_model("auto", "Bonjour")
        self.assertEqual(cands, ["anthropic:modele-a"])
        # Filtre désactivé ([] = tout afficher) : repli historique, premier disponible.
        app.settings.update({"default_model": "", "model_picker_providers": []})
        cands, _, _ = app.brain.pick_model("auto", "Bonjour")
        self.assertTrue(cands[0].startswith("anthropic:"), cands)
        # Ollama indisponible : Gemini prend le relais en secours.
        fg = self.fake("gemini", lambda b: "ok", models=("gemini-4-neon", "gemini-helium"))
        app2 = make_app(self.tmp, {"anthropic": fa, "gemini": fg}, default_model="", model_picker_providers=["ollama", "gemini"])
        cands, _, _ = app2.brain.pick_model("auto", "Bonjour")
        self.assertEqual(cands, ["gemini:gemini-helium"])  # un seul Gemini : Helium


class SimpleChat(Base):
    def test_simple_request_costs_a_single_call(self):
        f = self.fake("anthropic", lambda b: "Tokyo.")
        app = make_app(self.tmp, {"anthropic": f}, default_model="anthropic:modele-a")
        c = app.store.create_conversation()
        ev = run_chat(app, c["id"], "Quelle est la capitale du Japon ?")
        an = [e for e in ev if e["type"] == "analysis"][0]
        self.assertEqual((an["route"], an["deep"], an["repeated"]), ("quick", False, None))
        self.assertEqual([e for e in ev if e["type"] == "meta"][0]["strategy"], "directe")
        self.assertEqual(len([r for r in f.requests if r[0] == "POST"]), 1)
        run = app.store.runs()[0]
        self.assertEqual((run["strategy"], run["calls"], run["steps"]), ("directe", 1, 0))
        self.assertTrue(run["ok"])
        app.store.close()

    def test_complex_request_is_not_decomposed(self):
        # 0.9.0 : plus d'orchestrateur — une demande complexe reste une réponse simple, un seul appel.
        f = self.fake("anthropic", lambda b: "Voici le plan complet, en une réponse.")
        app = make_app(self.tmp, {"anthropic": f}, default_model="anthropic:modele-a")
        c = app.store.create_conversation()
        ev = run_chat(app, c["id"], "Prépare un plan d'action complet : liste les pièces, calcule le couple, "
                                    "propose un planning puis rédige un mail")
        self.assertFalse([e for e in ev if e["type"] in ("steps_plan", "step", "mission")])
        self.assertEqual(text_of(ev), "Voici le plan complet, en une réponse.")
        self.assertEqual(len([r for r in f.requests if r[0] == "POST"]), 1)
        app.store.close()

    def test_controls_flag_fake_actions(self):
        f = self.fake("anthropic", lambda b: "C'est fait, j'ai envoyé le mail à ton tuteur.")
        app = make_app(self.tmp, {"anthropic": f}, default_model="anthropic:modele-a")
        c = app.store.create_conversation()
        ev = run_chat(app, c["id"], "Envoie le mail à mon tuteur")
        items = [e for e in ev if e["type"] == "controls"][0]["items"]
        self.assertEqual(items[0]["level"], "attention")
        self.assertIn("j'ai envoyé", items[0]["text"])
        app.store.close()

    def test_repeated_question_and_app_tool(self):
        f = self.fake("anthropic", lambda b: "Réponse.")
        app = make_app(self.tmp, {"anthropic": f}, default_model="anthropic:modele-a",
                       apps=[{"name": "Calculatrice", "target": "calc.exe"}])
        c = app.store.create_conversation()
        run_chat(app, c["id"], "Comment fonctionne un réducteur à engrenages ?")
        ev = run_chat(app, c["id"], "Comment fonctionne un réducteur à engrenages")
        an = [e for e in ev if e["type"] == "analysis"][0]
        self.assertIsNotNone(an["repeated"])
        self.assertIn("Ne répète pas ta réponse précédente", f.last_body()["system"])
        ev = run_chat(app, c["id"], "Lance la calculatrice")
        tool = [e for e in ev if e["type"] == "analysis"][0]["tools"][0]
        self.assertEqual((tool["tool"], tool["name"], tool["needs_confirmation"]), ("application", "Calculatrice", True))
        app.store.close()

    def test_interrupted_answer_is_traced(self):
        f = self.fake("ollama", lambda b: "Un deux trois quatre cinq six sept huit neuf dix")
        app = make_app(self.tmp, {"ollama": f})
        c = app.store.create_conversation()
        gen = app.brain.chat(c["id"], "Compte jusqu'à dix")
        for e in gen:
            if e["type"] == "delta":
                break
        gen.close()
        run = app.store.runs()[0]
        self.assertFalse(run["ok"])
        self.assertTrue(run["message_id"])
        app.store.close()


class SmartMemory(Base):
    def setUp(self):
        super().setUp()
        self.s = mem.Store(Path(self.tmp) / "t.db")

    def tearDown(self):
        self.s.close()
        super().tearDown()

    def test_old_database_is_migrated(self):
        self.s.close()
        path = Path(self.tmp) / "old.db"
        db = sqlite3.connect(str(path))
        db.executescript("""CREATE TABLE memories(id INTEGER PRIMARY KEY AUTOINCREMENT, content TEXT NOT NULL,
          category TEXT NOT NULL, importance INTEGER NOT NULL DEFAULT 3, kind TEXT NOT NULL DEFAULT 'durable',
          source TEXT NOT NULL DEFAULT 'manuel', title TEXT, created REAL NOT NULL, updated REAL NOT NULL,
          expires_at REAL, last_used REAL, use_count INTEGER NOT NULL DEFAULT 0, vec_local BLOB, vec_ext BLOB, vec_model TEXT);""")
        for content, cat, kind in (("Projet treuil", "projets", "durable"), ("Aime le café", "préférences", "durable"),
                                   ("Utilise SolidWorks 2024", "connaissances", "durable"), ("Oral jeudi", "tâches", "temporaire")):
            db.execute("INSERT INTO memories(content,category,kind,created,updated) VALUES(?,?,?,1,1)", (content, cat, kind))
        db.commit()
        db.close()
        self.s = mem.Store(path)
        got = {m["content"]: m["nature"] for m in self.s.list_memories()}
        self.assertEqual(got, {"Projet treuil": "projet", "Aime le café": "personnelle",
                               "Utilise SolidWorks 2024": "technique", "Oral jeudi": "temporaire"})

    def test_versions_keep_history_and_restore(self):
        r = self.s.add_memory("L'utilisateur habite à Limoges", "profil", 4)
        self.s.update_memory(r["id"], {"content": "L'utilisateur habite à Bordeaux"})
        self.s.update_memory(r["id"], {"importance": 4})  # rien ne change : pas de version inutile
        vs = self.s.versions(r["id"])
        self.assertEqual([v["content"] for v in vs], ["L'utilisateur habite à Limoges"])
        self.s.restore_version(r["id"], vs[0]["id"])
        self.assertEqual(self.s.get_memory(r["id"])["content"], "L'utilisateur habite à Limoges")
        self.assertEqual(len(self.s.versions(r["id"])), 2)
        self.assertTrue(self.s.search_memories("Limoges"))
        self.s.delete_memory(r["id"])
        last = self.s.versions(r["id"])[0]
        self.assertEqual(last["reason"], "supprimé")
        self.assertEqual([d["memory_id"] for d in self.s.deleted_memories()], [r["id"]])
        self.s.restore_version(r["id"], last["id"])  # un souvenir supprimé peut être récupéré
        self.assertEqual(self.s.get_memory(r["id"])["content"], "L'utilisateur habite à Limoges")
        self.assertTrue(self.s.search_memories("Limoges"))
        self.assertEqual(self.s.deleted_memories(), [])

    def test_rephrased_queries_find_memories(self):
        self.s.add_memory("L'utilisateur fait son stage dans une entreprise d'usinage", "projets", 3)
        self.s.add_memory("L'utilisateur roule dans une voiture électrique", "profil", 3)
        self.s.add_memory("L'utilisateur préfère les explications avec un exemple chiffré", "préférences", 4)
        self.assertIn("usinage", self.s.search_memories("Où est-ce que je bosse ?")[0]["content"])
        self.assertIn("voiture", self.s.search_memories("Parle-moi de ma bagnole")[0]["content"])
        self.assertIn("électrique", self.s.search_memories("électriques")[0]["content"])
        self.assertEqual(self.s.search_memories("Quelle est la capitale du Pérou ?"), [])
        # une préférence importante accompagne toutes les demandes
        res = self.s.search_memories("Explique la loi d'Ohm", always_core=True)
        self.assertTrue(any("exemple chiffré" in m["content"] for m in res))

    def test_proposals(self):
        r = self.s.add_memory("L'utilisateur vise un stage en bureau d'études", "projets", 3)
        pid = self.s.add_proposal(r["id"], "L'utilisateur a trouvé un stage chez Legrand", "projets", 4, "durable",
                                  None, "projet", "stage", "il annonce avoir trouvé")
        self.assertEqual(self.s.add_proposal(r["id"], "L'utilisateur a trouvé un stage chez Legrand", "projets", 4,
                                             "durable", None, "projet", "stage", "doublon"), pid)
        self.assertEqual(self.s.get_memory(r["id"])["content"], "L'utilisateur vise un stage en bureau d'études")
        self.s.decide_proposal(pid, True)
        m = self.s.get_memory(r["id"])
        self.assertEqual((m["content"], m["project"]), ("L'utilisateur a trouvé un stage chez Legrand", "stage"))
        self.assertEqual(self.s.versions(r["id"])[0]["content"], "L'utilisateur vise un stage en bureau d'études")
        with self.assertRaises(ValueError):
            self.s.decide_proposal(pid, False)
        pid2 = self.s.add_proposal(r["id"], "Autre", "projets", 3, "durable", None, "projet", None, "x")
        self.s.decide_proposal(pid2, False)
        self.assertEqual(self.s.get_memory(r["id"])["content"], "L'utilisateur a trouvé un stage chez Legrand")
        self.assertEqual(self.s.stats()["proposals"], 0)

    def test_habits_are_computed_not_guessed(self):
        c = self.s.create_conversation()
        self.s.add_message(c["id"], "user", "bonjour")
        self.assertEqual(self.s.observed_habits()["summary"], "")  # trop tôt pour généraliser
        evening = time.mktime((2026, 11, 10, 21, 0, 0, 0, 0, -1))
        for i in range(24):
            mid = self.s.add_message(c["id"], "user", "Corrige ma fonction Python " + "x" * 40)
            self.s.db.execute("UPDATE messages SET created=? WHERE id=?", (evening + i * 60, mid))
            self.s.add_message(c["id"], "assistant", "ok", "x:y", {"route": "code"})
        self.s.db.commit()
        h = self.s.observed_habits()
        self.assertTrue(h["enough"])
        self.assertIn("le soir", h["summary"])
        self.assertIn("programmation (100 %)", h["summary"])


class SmartMemoryInConversation(Base):
    def extract_script(self, items, answer="D'accord."):
        def script(b):
            s = blob(b)
            if "Tu gères la mémoire" in s:
                return json.dumps(items, ensure_ascii=False)
            if "mots-clés, synonymes" in s:
                return '["logement", "Limoges"]'
            return answer
        return script

    def test_update_is_proposed_then_accepted(self):
        f = self.fake("anthropic", lambda b: "")
        app = make_app(self.tmp, {"anthropic": f}, default_model="anthropic:modele-a", memory_auto_extract=True)
        old = app.store.add_memory("L'utilisateur habite à Limoges", "profil", 4)
        f.script = self.extract_script([{"contenu": "L'utilisateur habite à Bordeaux depuis novembre", "categorie": "profil",
                                         "nature": "personnelle", "importance": 4, "type": "durable",
                                         "remplace": old["id"], "raison": "il a déménagé"}])
        c = app.store.create_conversation()
        ev = run_chat(app, c["id"], "J'ai déménagé, j'habite à Bordeaux maintenant")
        m = [e for e in ev if e["type"] == "memories"][0]
        self.assertEqual(m["saved"], [])
        self.assertEqual(m["proposed"][0]["previous"], "L'utilisateur habite à Limoges")
        self.assertEqual(app.store.get_memory(old["id"])["content"], "L'utilisateur habite à Limoges")  # rien d'écrasé
        prompt = [r[3] for r in f.requests if r[0] == "POST" and "Tu gères la mémoire" in blob(r[3])][0]
        self.assertIn(f"#{old['id']} L'utilisateur habite à Limoges", blob(prompt))
        app.store.decide_proposal(m["proposed"][0]["id"], True)
        self.assertIn("Bordeaux", app.store.get_memory(old["id"])["content"])
        app.store.close()

    def test_update_applied_automatically_keeps_history(self):
        f = self.fake("anthropic", lambda b: "")
        app = make_app(self.tmp, {"anthropic": f}, default_model="anthropic:modele-a", memory_auto_extract=True,
                       memory_update_mode="auto")
        old = app.store.add_memory("L'utilisateur utilise SolidWorks 2022", "connaissances", 3)
        f.script = self.extract_script([
            {"contenu": "L'utilisateur utilise SolidWorks 2025", "categorie": "connaissances", "nature": "technique",
             "remplace": old["id"], "raison": "mise à niveau"},
            {"contenu": "L'utilisateur travaille sur le projet de treuil avec Hugo", "categorie": "projets",
             "nature": "projet", "projet": "Treuil", "remplace": 999999},   # numéro inconnu : nouveau souvenir
            {"contenu": "Ok ?", "categorie": "divers"}])                    # trop court : ignoré
        c = app.store.create_conversation()
        ev = run_chat(app, c["id"], "Je suis passé à SolidWorks 2025, et je bosse sur le treuil avec Hugo")
        m = [e for e in ev if e["type"] == "memories"][0]
        self.assertEqual(m["updated"][0]["content"], "L'utilisateur utilise SolidWorks 2025")
        self.assertEqual(len(m["saved"]), 1)
        self.assertEqual((m["saved"][0]["nature"], m["saved"][0]["project"]), ("projet", "Treuil"))
        v = app.store.versions(old["id"])[0]
        self.assertEqual(v["content"], "L'utilisateur utilise SolidWorks 2022")
        self.assertTrue(v["reason"].startswith("mis à jour automatiquement"))
        self.assertEqual(app.store.projects()[0]["project"], "Treuil")
        app.store.close()

    def test_rephrased_search_by_model(self):
        f = self.fake("anthropic", lambda b: "")
        app = make_app(self.tmp, {"anthropic": f}, default_model="anthropic:modele-a")
        app.store.add_memory("Le logement actuel est un studio à Limoges, rue Jean Jaurès", "divers", 3)
        f.script = self.extract_script([], answer="Tu vis dans un studio à Limoges.")
        c = app.store.create_conversation()
        ev = run_chat(app, c["id"], "Rappelle-moi où je réside")
        meta = [e for e in ev if e["type"] == "meta"][0]
        self.assertEqual(meta["memories"][0]["found_by"], "reformulation")
        self.assertIn("studio à Limoges", f.last_body()["system"])
        app.settings.update({"memory_query_expansion": False})
        ev = run_chat(app, c["id"], "Rappelle-moi encore où je réside, s'il te plaît")
        self.assertEqual([e for e in ev if e["type"] == "meta"][0]["memories"], [])
        app.store.close()

    def test_habits_reach_the_model(self):
        f = self.fake("anthropic", lambda b: "ok")
        app = make_app(self.tmp, {"anthropic": f}, default_model="anthropic:modele-a")
        c = app.store.create_conversation()
        for i in range(21):
            app.store.add_message(c["id"], "user", f"question {i}")
        run_chat(app, c["id"], "Encore une question")
        self.assertIn("Habitudes observées", f.last_body()["system"])
        app.settings.update({"habits_in_context": False})
        run_chat(app, c["id"], "Et une autre")
        self.assertNotIn("Habitudes observées", f.last_body()["system"])
        app.store.close()


class BrainHttp(Base):
    def setUp(self):
        super().setUp()
        self.f = self.fake("anthropic", lambda b: "Réponse.")
        self.app = make_app(self.tmp, {"anthropic": self.f}, default_model="anthropic:modele-a")
        self.httpd = serve(self.app, 0)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.app.store.close()
        super().tearDown()

    def call(self, method, path, body=None):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method,
                                     headers={"Content-Type": "application/json", "X-Milo-Token": self.app.token},
                                     data=json.dumps(body).encode() if body is not None else None)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=20) as r:
                raw = r.read().decode("utf-8")
                return r.status, (raw if raw.startswith("data:") else json.loads(raw or "null"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_brain_and_memory_routes(self):
        cid = self.call("POST", "/api/conversations", {})[1]["id"]
        self.call("POST", "/api/chat", {"conversation_id": cid, "message": "Bonjour"})
        code, brain = self.call("GET", "/api/brain")
        self.assertEqual(code, 200)
        self.assertEqual(brain["stats"]["runs"], 1)
        self.assertEqual(brain["runs"][0]["strategy"], "directe")
        self.assertIn("habits", brain)
        m = self.call("POST", "/api/memories", {"content": "L'utilisateur code en Python", "category": "connaissances",
                                                "project": "Milo"})[1]
        self.assertEqual((m["nature"], m["project"]), ("technique", "Milo"))
        self.assertEqual(self.call("GET", "/api/memories?nature=technique")[1][0]["id"], m["id"])
        self.assertEqual(self.call("GET", "/api/memories?project=Autre")[1], [])
        self.call("PATCH", f"/api/memories/{m['id']}", {"content": "L'utilisateur code en Python et en TypeScript"})
        v = self.call("GET", f"/api/memories/{m['id']}/versions")[1]
        self.assertEqual(v["versions"][0]["content"], "L'utilisateur code en Python")
        self.call("POST", f"/api/memories/{m['id']}/restore", {"version_id": v["versions"][0]["id"]})
        self.assertEqual(self.app.store.get_memory(m["id"])["content"], "L'utilisateur code en Python")
        pid = self.app.store.add_proposal(m["id"], "L'utilisateur code en Rust", "connaissances", 3, "durable", None,
                                          "technique", "Milo", "test")
        self.assertEqual(self.call("GET", "/api/state")[1]["stats"]["proposals"], 1)
        self.assertEqual(self.call("POST", f"/api/memories/proposals/{pid}", {"action": "n'importe"})[0], 400)
        code, res = self.call("POST", f"/api/memories/proposals/{pid}", {"action": "accepter"})
        self.assertEqual(res["memory"]["content"], "L'utilisateur code en Rust")
        self.assertEqual(self.call("GET", "/api/memories/projects")[1][0]["project"], "Milo")
        st = self.call("POST", "/api/settings", {"memory_update_mode": "n'importe", "kb_enabled": True})[1]
        self.assertEqual(st["settings"]["memory_update_mode"], "valider")
        self.assertNotIn("kb_enabled", st["settings"])   # réglages des fonctions supprimées : ignorés
        for gone in ("/api/sphere", "/api/kb/documents", "/api/hub", "/api/research", 
                     "/api/missions", "/api/tools", "/api/agents/log", "/api/knowledge/import"):
            self.assertEqual(self.call("GET", gone)[0], 404, gone)


class FreeModeChatMemory(Base):
    """Mode gratuit étanche + pause par IA, chat et mémoire.

    Anciens réglages masqués (défaut/utilitaire/embeddings payants,
    sélecteur élargi) : jamais Claude ni autre payant, repli Ollama
    local puis Gemini Helium, message simple si rien de gratuit."""

    @staticmethod
    def posts(fake):
        return [r for r in fake.requests if r[0] == "POST"]

    def test_hidden_paid_settings_never_called_in_free_mode(self):
        def ollama_script(body):
            text = blob(body)
            if "Tu gères la mémoire" in text:
                return ('[{"contenu": "L’utilisateur s’appelle Maxence", '
                        '"categorie": "profil", "importance": 5, "type": "durable", "jours": null}]')
            if "vérificateur rigoureux" in text:
                return '{"ok": true, "problemes": []}'
            if "Décompose la demande" in text:
                return "1. Répondre simplement"
            return "Réponse locale gratuite."

        fa = self.fake("anthropic", lambda b: "Réponse Claude payante")
        fo = self.fake("ollama", ollama_script)
        fg = self.fake("gemini", lambda b: "Réponse Helium",
                       models=("gemini-pro", "gemini-helium"))
        fq = self.fake("qwen", lambda b: "Réponse Qwen",
                       models=("qwen-flash", "qwen-plus"))
        app = make_app(
            self.tmp,
            {"anthropic": fa, "ollama": fo, "gemini": fg, "qwen": fq},
            milo_free_mode=True,
            default_model="anthropic:modele-a",       # ancien réglage masqué
            utility_model="anthropic:modele-a",       # mémoire/plan/vérif
            embedding_model="openai:text-embedding-3-small",
            model_picker_providers=[],                # sélecteur élargi
            model_picker_only_models={},
            memory_auto_extract=True)
        # Claude n'est même pas sondé pour lister ses modèles.
        self.assertEqual(fa.requests, [])
        # Choix auto et choix manuel payant : repli Ollama puis Helium.
        cands, _, reason = app.brain.pick_model("auto", "Bonjour")
        self.assertEqual(cands, ["ollama:modele-a", "ollama:modele-b",
                                 "gemini:gemini-helium"])
        self.assertIn("gratuit", reason)
        cands, _, _ = app.brain.pick_model("anthropic:modele-a", "Bonjour")
        self.assertEqual(cands[0], "ollama:modele-a")
        cands, _, _ = app.brain.pick_model("gemini:gemini-pro", "Bonjour")
        self.assertEqual(cands[0], "ollama:modele-a")
        # Qwen gratuit reste réservé aux tâches de projet, pas au chat.
        cands, _, _ = app.brain.pick_model("qwen:qwen-flash", "Bonjour")
        self.assertEqual(cands[0], "ollama:modele-a")
        # Utilitaire mémoire et embeddings assainis.
        self.assertEqual(app.brain.utility_ref("anthropic:modele-a"),
                         "ollama:modele-a")
        self.assertEqual(app.brain.embedding_ref(), "")
        self.assertIsNone(app.brain.embed("souvenir"))
        with self.assertRaisesRegex(ProviderError, "Mode gratuit"):
            app.brain.reindex()
        # Chat profond complet : plan + réponse + vérification + mémoire,
        # tout en local, zéro appel payant.
        c = app.store.create_conversation()
        ev = run_chat(app, c["id"], "Je m'appelle Maxence, réponds-moi", deep=True)
        self.assertEqual(text_of(ev), "Réponse locale gratuite.")
        self.assertEqual([e for e in ev if e["type"] == "meta"][0]["model"],
                         "ollama:modele-a")
        self.assertEqual(len([e for e in ev if e["type"] == "memories"][0]["saved"]), 1)
        self.assertEqual(self.posts(fa), [])
        self.assertEqual(self.posts(fg), [])
        self.assertEqual(self.posts(fq), [])
        self.assertTrue(self.posts(fo))
        app.store.close()

    def test_no_free_model_simple_french_message_no_paid_call(self):
        fa = self.fake("anthropic", lambda b: "Claude")
        fg = self.fake("gemini", lambda b: "Gemini pro", models=("gemini-pro",))
        app = make_app(self.tmp, {"anthropic": fa, "gemini": fg},
                       milo_free_mode=True, default_model="anthropic:modele-a",
                       utility_model="gemini:gemini-pro")
        with self.assertRaisesRegex(ProviderError, "aucun modèle gratuit"):
            app.brain.pick_model("auto", "Bonjour")
        c = app.store.create_conversation()
        ev = run_chat(app, c["id"], "Bonjour")
        self.assertEqual(ev[-1]["type"], "error")
        self.assertIn("Mode gratuit actif", ev[-1]["message"])
        self.assertIn("Aucun modèle payant n'a été appelé", ev[-1]["message"])
        self.assertEqual(self.posts(fa), [])
        self.assertEqual(self.posts(fg), [])
        app.store.close()

    def test_paused_ai_respected_everywhere_and_reversible(self):
        fa = self.fake("anthropic", lambda b: "Claude")
        fo = self.fake("ollama", lambda b: "Local")
        fg = self.fake("gemini", lambda b: "Helium", models=("gemini-helium",))
        app = make_app(self.tmp, {"anthropic": fa, "ollama": fo, "gemini": fg},
                       milo_free_mode=False,
                       milo_paused_providers=["anthropic", "gemini"],
                       default_model="anthropic:modele-a",
                       utility_model="gemini:gemini-helium",
                       embedding_model="gemini:gemini-helium")
        self.assertEqual(fa.requests, [])  # en pause : même pas sondée
        self.assertEqual(fg.requests, [])
        cands, _, reason = app.brain.pick_model("auto", "Bonjour")
        self.assertEqual(cands, ["ollama:modele-a", "ollama:modele-b"])
        self.assertIn("en pause", reason)
        cands, _, _ = app.brain.pick_model("anthropic:modele-a", "Bonjour")
        self.assertEqual(cands[0], "ollama:modele-a")
        self.assertEqual(app.brain.utility_ref("anthropic:modele-a"),
                         "ollama:modele-a")
        self.assertIsNone(app.brain.embed("souvenir"))
        with self.assertRaisesRegex(ProviderError, "en pause"):
            app.brain.complete("anthropic:modele-a", "", [{"role": "user", "content": "x"}])
        with self.assertRaisesRegex(ProviderError, "en pause"):
            app.brain.complete("gemini:gemini-helium", "", [{"role": "user", "content": "x"}])
        self.assertEqual(self.posts(fa), [])
        self.assertEqual(self.posts(fg), [])
        # Réactivation : Claude redevient disponible sans redémarrer.
        app.settings.update({"milo_paused_providers": ["gemini"]})
        cands, _, _ = app.brain.pick_model("anthropic:modele-a", "Bonjour")
        self.assertEqual(cands, ["anthropic:modele-a"])
        app.store.close()

    def test_paused_free_models_leave_no_chat_fallback(self):
        # Ollama et Gemini en pause en mode gratuit : Qwen gratuit ne
        # prend pas le relais du chat, message simple, aucun appel.
        fo = self.fake("ollama", lambda b: "Local")
        fq = self.fake("qwen", lambda b: "Qwen", models=("qwen-flash",))
        app = make_app(self.tmp, {"ollama": fo, "qwen": fq},
                       milo_free_mode=True,
                       milo_paused_providers=["ollama", "gemini"])
        with self.assertRaisesRegex(ProviderError, "aucun modèle gratuit"):
            app.brain.pick_model("auto", "Bonjour")
        self.assertEqual(self.posts(fo), [])
        self.assertEqual(self.posts(fq), [])
        app.store.close()

    def test_memory_learn_and_verify_fall_back_from_paid_ref(self):
        fa = self.fake("anthropic", lambda b: "Claude")
        def ollama_script(body):
            if "vérificateur" in blob(body):
                return '{"ok": true, "problemes": []}'
            return ('[{"contenu": "L’utilisateur aime le vélo", '
                    '"categorie": "préférences", "importance": 3, "type": "durable", "jours": null}]')
        fo = self.fake("ollama", ollama_script)
        app = make_app(self.tmp, {"anthropic": fa, "ollama": fo},
                       milo_free_mode=True)
        out = app.brain.learn("anthropic:modele-a", "J'aime le vélo", "Noté", [])
        self.assertEqual(len(out["saved"]), 1)
        check = app.brain._verify("anthropic:modele-a", "Question", "Réponse")
        self.assertTrue(check["checked"])
        self.assertTrue(check["model"].startswith("ollama:"))
        self.assertEqual(self.posts(fa), [])
        app.store.close()

    def test_stream_guard_blocks_paid_but_keeps_free_project_models(self):
        fq = self.fake("qwen", lambda b: "Qwen gratuit", models=("qwen-flash", "qwen-plus"))
        fg = self.fake("gemini", lambda b: "Helium", models=("gemini-helium", "gemini-pro"))
        app = make_app(self.tmp, {"qwen": fq, "gemini": fg}, milo_free_mode=True)
        # Tâches de projet Milo : paliers gratuits autorisés.
        self.assertEqual(app.brain.complete(
            "qwen:qwen-flash", "", [{"role": "user", "content": "x"}]), "Qwen gratuit")
        self.assertEqual(app.brain.complete(
            "gemini:gemini-helium", "", [{"role": "user", "content": "x"}]), "Helium")
        for ref in ("qwen:qwen-plus", "gemini:gemini-pro", "anthropic:modele-a"):
            with self.assertRaisesRegex(ProviderError, "Mode gratuit"):
                app.brain.complete(ref, "", [{"role": "user", "content": "x"}])
        app.store.close()


if __name__ == "__main__":
    unittest.main()
