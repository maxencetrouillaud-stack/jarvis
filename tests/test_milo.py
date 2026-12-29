"""Tests du mode chef de projet Milo : aucun appel réseau, aucune vraie clé."""
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jarvis_core.config import Settings
from jarvis_core.keystore import SecretStore
from jarvis_core.milo import (Milo, assess_difficulty, choose_model, estimate_cost,
                              heuristic_plan, model_tier_price, serve_remote)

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


class MiloTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.settings = Settings(home / "settings.json")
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
        self.assertTrue(all(c.startswith("ollama:") for c in self.brain.calls))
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

    def test_remote_refuses_public_bind(self):
        with self.assertRaises(ValueError):
            serve_remote(self.milo, "0.0.0.0", 0)


if __name__ == "__main__":
    unittest.main()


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
