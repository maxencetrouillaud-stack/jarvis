"""Tests du lancement d'applications (voix) ; la sphère 3D a été supprimée en 0.9.0."""
import json
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jarvis_core import launcher  # noqa: E402
from jarvis_core.server import App, serve  # noqa: E402

class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jarvis-sph-"))
        self.app = App(self.tmp)

    def tearDown(self):
        self.app.close()
        shutil.rmtree(self.tmp, ignore_errors=True)


class Apps(Base):
    def setUp(self):
        super().setUp()
        self.ran = []
        self.app.app_runner = self.ran.append
        self.app.settings.update({"apps": [{"name": "Calculatrice", "target": "calc.exe"}, {"name": "Excel", "target": "excel.exe"},
                                           {"name": "Bloc-notes", "target": "notepad.exe"}]})
        self.httpd = serve(self.app, 0)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def call(self, method, path, body=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method,
                                     headers={"Content-Type": "application/json", "X-Milo-Token": self.app.token},
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_only_whitelisted_apps_run(self):
        self.assertEqual(self.call("POST", "/api/apps/launch", {"query": "Lance la calculatrice s'il te plaît"})[1],
                         {"launched": True, "name": "Calculatrice"})
        self.assertEqual(self.call("POST", "/api/apps/launch", {"query": "ouvre le bloc notes"})[1]["name"], "Bloc-notes")
        self.assertEqual(self.call("POST", "/api/apps/launch", {"query": "ouvre EXCEL"})[1]["name"], "Excel")
        for q in ("lance photoshop", "lance cmd.exe /c del", "excellent travail", "calc.exe", "", "lance ../../x"):
            self.assertEqual(self.call("POST", "/api/apps/launch", {"query": q})[1], {"launched": False}, q)
        self.assertEqual(self.ran, ["calc.exe", "notepad.exe", "excel.exe"])   # jamais le texte prononcé, toujours la cible réglée
        self.assertEqual(len(self.call("GET", "/api/actions")[1]), 3)

    def test_failure_is_reported_and_logged(self):
        def boom(_):
            raise FileNotFoundError("introuvable")
        self.app.app_runner = boom
        r = self.call("POST", "/api/apps/launch", {"query": "lance excel"})[1]
        self.assertFalse(r["launched"])
        self.assertIn("Impossible de lancer Excel", r["error"])
        self.assertEqual(self.call("GET", "/api/actions")[1][0]["ok"], 0)

    def test_settings_are_sanitised(self):
        st = self.call("POST", "/api/settings", {"apps": [{"name": "  Mon   Appli ", "target": ' "C:\\x y\\a.exe" '}, {"name": "", "target": "x"},
                                                           {"name": "mon appli", "target": "doublon"}, "pas un objet", {"name": "N", "target": "a\nb"}],
                                                  "voice_wake_word": "  Dis   JARVIS  "})[1]
        self.assertEqual(st["settings"]["apps"], [{"name": "Mon Appli", "target": "C:\\x y\\a.exe"}])
        self.assertEqual(st["settings"]["voice_wake_word"], "dis jarvis")
        self.assertEqual(self.call("POST", "/api/settings", {"voice_wake_word": "   "})[1]["settings"]["voice_wake_word"], "jarvis")

    def test_sphere_api_is_gone(self):
        for path in ("/api/sphere", "/api/sphere/version", "/api/sphere/node?id=m:1"):
            self.assertEqual(self.call("GET", path)[0], 404, path)

    def test_default_apps_helper(self):
        self.assertEqual(launcher.find([{"name": "Explorateur de fichiers", "target": "explorer.exe"}, {"name": "Fichiers", "target": "x"}],
                                       "ouvre l'explorateur de fichiers")["target"], "explorer.exe")   # le nom le plus long l'emporte


if __name__ == "__main__":
    unittest.main(verbosity=2)
