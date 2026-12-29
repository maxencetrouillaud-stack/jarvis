"""Lance Milo sur un dossier temporaire avec les faux fournisseurs (pour le test de l'interface)."""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import Fake, FakeComfy, FakeImages, FakeWeb  # noqa: E402
from jarvis_core.webfetch import Wikipedia  # noqa: E402
from jarvis_core.providers import REGISTRY  # noqa: E402
from jarvis_core.server import App, serve  # noqa: E402


COMPTEUR = """<!doctype html><html lang="fr"><head><title>Compteur</title><style>body{font-family:sans-serif;padding:20px}
button{font-size:18px;padding:8px 16px}</style></head><body><h1 id="titre">Compteur d'atelier</h1><button id="plus">Ajouter</button>
<p id="v">0</p><script>let n=0;document.getElementById('plus').onclick=()=>{n++;document.getElementById('v').textContent=n;};</script>
</body></html>"""


def studio_script(s):
    """Réponses du service artefacts pour le test de l'interface."""
    if "Tu crées un ARTEFACT" in s:
        return "TITRE: Compteur d'atelier\nTYPE: html\n```html\n" + COMPTEUR + "\n```"
    if "Tu modifies un artefact" in s:
        if "plus grand" in s:
            return "<<<<<<< CHERCHER\nbutton{font-size:18px;padding:8px 16px}\n=======\nbutton{font-size:30px;padding:14px 26px}\n>>>>>>> REMPLACER"
        return ('<<<<<<< CHERCHER\n<h1 id="titre">Compteur d\'atelier</h1>\n=======\n'
                '<h1 id="titre" style="color:#e11">Compteur rouge</h1>\n>>>>>>> REMPLACER')
    return None


def script(body):
    s = json.dumps(body, ensure_ascii=False)
    st = studio_script(s)
    if st is not None:
        return st
    if "Tu gères la mémoire" in s:
        import re
        ex = s.split("Échange :")[-1]
        known = re.search(r"#(\d+) L'utilisateur est étudiant en BUT GMP", s)
        if "deuxième année" in ex and known:
            return json.dumps([{"contenu": "L'utilisateur est étudiant en deuxième année de BUT GMP à Limoges",
                                "categorie": "profil", "nature": "personnelle", "importance": 5, "type": "durable",
                                "remplace": int(known.group(1)), "raison": "il est passé en deuxième année"}],
                              ensure_ascii=False)
        if "BUT GMP" in ex:
            return ('[{"contenu": "L\'utilisateur est étudiant en BUT GMP à Limoges", "categorie": "profil", '
                    '"importance": 5, "type": "durable", "jours": null}]')
        return "[]"
    if "Décompose la demande" in s:
        return "1. Rappeler la formule du couple\n2. Convertir les unités\n3. Calculer et conclure"
    if "vérificateur rigoureux" in s:
        return '{"ok": false, "problemes": ["Le rayon doit être converti en mètres : 60 mm = 0,06 m"]}'
    if "Un contrôle a relevé" in s:
        return "Avec **r = 0,06 m** : C = F × r = 2000 × 0,06 = **120 N·m**."
    if "couple" in s:
        return "C = F × r = 2000 × 60 = **120 000 N·m**."
    if "BUT GMP" in s and "<memoire>" in s:
        return "Oui : vous êtes étudiant en **BUT GMP à Limoges**.\n\n<script>alert('xss')</script>"
    return ("Bien noté.\n\nVoici un exemple :\n\n```python\nprint('Bonjour')\n```\n\n"
            "- point un\n- point deux")


def main():
    home = Path(tempfile.mkdtemp(prefix="jarvis-demo-"))
    fa, fo = Fake("anthropic", script, models=("claude-test-grand", "claude-test-rapide")), \
        Fake("ollama", script, models=("llama-test:8b",))
    web = FakeWeb()
    web.articles = {"Soudage": "Le soudage est un procédé d'assemblage permanent.\n\n== Procédés ==\nTIG et MIG-MAG.",
                    "Flambage": "Le flambage est une instabilité d'une poutre comprimée, décrite par la formule d'Euler."}
    web.articles["Module de Young"] = (
        "Le module de Young est la constante qui relie la contrainte de traction et la déformation d'un solide "
        "élastique. Le module de Young de l'acier vaut environ 210 GPa. Il caractérise la rigidité.")
    app = App(home, {"wikipedia": Wikipedia(web.url + "/w/api.php", True), "allow_private": True})
    app.settings.update({"providers": {
        "anthropic": {"base_url": fa.url}, "ollama": {"base_url": fo.url},
        "openai": {"enabled": False}, "gemini": {"enabled": False}}})
    app.settings.update({"apps": [{"name": "Calculatrice", "target": "calc-test"}]})
    # espace de travail : faux générateur d'images (format Gemini) et pages web locales pour le navigateur
    gi = FakeImages()
    app.settings.update({"providers": {"gemini": {"base_url": gi.url, "enabled": False}}, "browser_engine": "lecture",
                         "image_provider": "gemini"})
    app.keys.set("gemini", "cle-test")
    web.pages["/treuil"] = ("text/html; charset=utf-8", (
        "<html><head><title>Treuils électriques</title><script>alert('page')</script></head><body><nav>Menu</nav><main>"
        "<h1>Choisir un treuil</h1><p>Un treuil électrique de 500 kg convient à la plupart des ateliers. Le couple moteur "
        "dépend du rayon du tambour et de la charge levée, ainsi que du rendement du réducteur choisi.</p>"
        "<p>Voir aussi <a href='/levage'>les règles de levage</a>.</p>"
        "<table><tr><th>Charge</th><th>Vitesse</th></tr><tr><td>500 kg</td><td>4 m/min</td></tr></table></main></body></html>").encode())
    web.pages["/levage"] = ("text/html", "<html><head><title>Règles de levage</title></head><body><p>Toujours vérifier la charge maximale d'utilisation avant de lever une charge, et ne jamais passer sous la charge.</p></body></html>".encode())
    app.demo_web = web.url
    app.demo_comfy = FakeComfy().url
    app.app_runner = lambda target: None   # aucun programme n'est réellement lancé pendant le test
    httpd = serve(app, 0)
    print(httpd.server_address[1], app.demo_web, app.demo_comfy, flush=True)   # port de Milo, puis adresse des pages de test
    httpd.serve_forever()


if __name__ == "__main__":
    main()
