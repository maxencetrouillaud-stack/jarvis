"""Tests de l'espace de travail : socle commun, artefacts et images (services internes du
visualiseur), navigateur sans chercheur (faux fournisseurs, pages locales, vrai Chromium)."""
import json
import re
import sys
import threading
import time
import unittest
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import Fake, FakeCloudflare, FakeComfy, FakeImages, FakeWeb, png  # noqa: E402
from test_core import Base, blob, text_of  # noqa: E402
from jarvis_core import artifacts as art  # noqa: E402
from jarvis_core.browser import SEARCH_PAGES, Browser, BrowserError, Chromium, Reader, classify_input, read_html  # noqa: E402
from jarvis_core.webfetch import Wikipedia  # noqa: E402
from jarvis_core.providers import REGISTRY  # noqa: E402
from jarvis_core.server import App, serve  # noqa: E402
from jarvis_core.workspace import EventBus  # noqa: E402

try:
    import playwright  # noqa: F401
    HAS_PW = True
except ImportError:
    HAS_PW = False

HTML_APP = """<!doctype html><html lang="fr"><head><title>Compteur</title><style>body{font-family:sans-serif}</style></head>
<body><h1 id="titre">Compteur</h1><button id="plus">Ajouter</button><p id="v">0</p>
<script>let n=0;document.getElementById('plus').onclick=()=>{n++;document.getElementById('v').textContent=n;};</script>
</body></html>"""
BROKEN_APP = HTML_APP.replace("let n=0;", "let n=0; inexistante();")


def studio_app(tmp, fakes=None, options=None, **settings):
    fakes = fakes or {}
    app = App(Path(tmp), options or {})
    provs = {pid: {"enabled": pid in fakes, "base_url": fakes[pid].url if pid in fakes else "http://127.0.0.1:9"}
             for pid in REGISTRY}
    # Tests historiques hors mode gratuit ; les tests du mode gratuit
    # l'activent explicitement (milo_free_mode=True).
    app.settings.update({"providers": provs, "memory_auto_extract": False,
                         "milo_free_mode": False, **settings})
    for pid in fakes:
        app.keys.set(pid, "cle-test")
    app.brain.refresh_models()
    return app


def wait(pred, timeout=30, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    raise AssertionError("délai dépassé")


# ============================================================================ socle
class Foundation(Base):
    def test_event_bus_since_and_wait(self):
        bus = EventBus(keep=5)
        got = []
        th = threading.Thread(target=lambda: got.extend(bus.since(0, 5)))
        th.start()
        time.sleep(0.1)
        bus.publish("browser", tab_id="t1", action="ouvert")
        th.join(3)
        self.assertEqual(got[0]["topic"], "browser")
        for i in range(8):
            bus.publish("agent", n=i)
        self.assertEqual(len(bus.since(0, 0)), 5)            # tampon borné
        self.assertEqual(bus.since(bus.last_id, 0.05), [])   # rien de neuf : attente bornée

    def test_projects_resources_and_signatures(self):
        app = studio_app(self.tmp)
        ws = app.ws
        app.store.add_memory("L'utilisateur avance sur le treuil", "projets", 3, nature="projet", project="Treuil")
        names = [p["name"] for p in ws.projects()]
        self.assertIn("Treuil", names)                         # projets de la mémoire = projets de l'espace de travail
        pid = ws.ensure_project("treuil")                      # insensible à la casse : pas de doublon
        self.assertEqual(len([p for p in ws.projects() if p["name"].lower() == "treuil"]), 1)
        with self.assertRaises(ValueError):
            ws.create_project("TREUIL")
        ws.update_project(pid, {"name": "Treuil Huchez", "objective": "Concevoir le treuil"})
        self.assertEqual(app.store.projects()[0]["project"], "Treuil Huchez")   # les souvenirs suivent le nouveau nom
        r1 = ws.add_file("image", png(), "image/png", "bleu", pid)
        r2 = ws.add_file("image", png(), "image/png", "bleu encore", pid)
        self.assertEqual(r1["id"], r2["id"])                   # même contenu, même projet : dédupliqué
        self.assertTrue(r1["src"].startswith(f"/media/r/{r1['id']}?s="))
        self.assertTrue(ws.check(f"r{r1['id']}", r1["src"].split("s=")[1]))
        self.assertFalse(ws.check(f"r{r1['id'] + 1}", r1["src"].split("s=")[1]))
        s1 = ws.add_source("https://exemple.fr/a", "Page A", "extrait", pid)
        s2 = ws.add_source("https://exemple.fr/a", "Page A (maj)", "", pid)
        self.assertEqual(s1["id"], s2["id"])
        d = ws.project_detail(pid)
        self.assertEqual((d["counts"]["images"], d["counts"]["sources"], d["counts"]["memories"]), (1, 1, 1))
        c = app.store.create_conversation()
        a = app.artifacts.create("Plan", "markdown", "# Plan du treuil", conv_id=c["id"])
        ws.set_conversation_project(c["id"], pid)      # ce que la conversation a produit rejoint le projet
        self.assertEqual(app.artifacts.get(a["id"])["project_id"], pid)
        app.close()

    def test_temporary_images_are_purged_unless_used(self):
        app = studio_app(self.tmp)
        ws = app.ws
        keep = ws.add_file("image", png((1, 2, 3)), "image/png", "utilisée")
        gone = ws.add_file("image", png((9, 9, 9)), "image/png", "oubliée")
        saved = ws.add_file("image", png((5, 5, 5)), "image/png", "enregistrée", saved=True)
        app.artifacts.create("A", "html", f'<img src="jarvis-image:{keep["id"]}">')
        ws._x("UPDATE resources SET created=created-30*86400")
        self.assertEqual(ws.purge_temporary(7), 1)
        self.assertIsNone(ws.resource(gone["id"]))
        self.assertIsNotNone(ws.resource(keep["id"]))
        self.assertIsNotNone(ws.resource(saved["id"]))
        app.close()

    def test_backup_keeps_saved_creations(self):
        import zipfile
        app = studio_app(self.tmp)
        kept = app.ws.add_file("image", png(), "image/png", "gardée", saved=True)
        app.ws.add_file("image", png((1, 1, 1)), "image/png", "temporaire")
        name = app.backups.create("manuel")
        files = [n for n in zipfile.ZipFile(app.home / "backups" / name).namelist() if n.startswith("files/")]
        self.assertEqual(len(files), 1)                       # l'image temporaire n'est pas sauvegardée
        p, _ = app.ws.resource_path(kept["id"])
        p.unlink()
        app.backups.restore(name)
        self.assertIsNotNone(app.ws.resource_path(kept["id"])[0])
        app.close()


# ============================================================================ artefacts
class Artifacts(Base):
    def test_parse_and_edit_blocks(self):
        raw = "TITRE: Compteur\nTYPE: html\n```html\n" + HTML_APP + "\n```"
        self.assertEqual(art.parse_creation(raw)[:2], ("Compteur", "html"))
        self.assertEqual(art.parse_creation("```jsx\nexport default function App(){return <p>Salut</p>}\n```")[1], "react")
        with self.assertRaises(art.ArtifactError):
            art.parse_creation("Je ne peux pas.")
        edits = ("<<<<<<< CHERCHER\n<h1 id=\"titre\">Compteur</h1>\n=======\n<h1 id=\"titre\">Mon compteur</h1>\n"
                 ">>>>>>> REMPLACER")
        new, n = art.apply_edits(HTML_APP, edits)
        self.assertIn("Mon compteur", new)
        self.assertEqual(n, 1)
        loose = "<<<<<<< CHERCHER\n<button   id=\"plus\">Ajouter</button>\n=======\n<button id=\"plus\">+1</button>\n>>>>>>> REMPLACER"
        self.assertIn(">+1<", art.apply_edits(HTML_APP, loose)[0])     # espaces différents tolérés
        with self.assertRaises(art.ArtifactError):
            art.apply_edits(HTML_APP, "<<<<<<< CHERCHER\nabsent\n=======\nx\n>>>>>>> REMPLACER")

    def test_render_is_isolated(self):
        doc, missing = art.build_document("T", "html", HTML_APP.replace("<p id", '<img src="jarvis-image:7"><p id'),
                                          {7: "data:image/png;base64,AAA"})
        self.assertIn("connect-src 'none'", doc)
        self.assertIn("form-action 'none'", doc)
        self.assertIn("data:image/png;base64,AAA", doc)
        self.assertIn("jarvis:true", doc)          # script d'aide (erreurs, sélection d'élément)
        self.assertEqual(missing, [])
        doc, missing = art.build_document("T", "html", '<img src="jarvis-image:99">')
        self.assertEqual(missing, [99])
        react, _ = art.build_document("R", "react", 'import React, { useState } from "react";\n'
                                                     "export default function Compteur(){const [n,s]=useState(0);"
                                                     "return <button onClick={()=>s(n+1)}>{n}</button>}")
        self.assertIn("React.createElement(Compteur)", react)
        self.assertNotIn('from "react"', react)
        exp, _ = art.build_document("T", "html", HTML_APP, helper=False)
        self.assertNotIn("jarvis:true", exp)
        slides, _ = art.build_document("P", "slides", "# Un\n\n---\n\n# Deux")
        self.assertIn("marked.parse", slides)

    def test_static_checks(self):
        issues = art.static_check("html", '<html><body><script src="https://evil.example/x.js"></script>'
                                          '<img src="jarvis-image:5"><script>fetch("/api")</script></body></html>', [])
        texts = " ".join(i["text"] for i in issues)
        self.assertIn("non autorisée", texts)
        self.assertIn("jarvis-image:5", texts)
        self.assertIn("réseau", texts)
        self.assertTrue(any("lodash" in i["text"] for i in art.static_check(
            "react", 'import _ from "lodash";\nexport default function App(){return null}')))
        self.assertEqual(art.static_check("html", HTML_APP), [])

    def test_versions_restore_and_export(self):
        app = studio_app(self.tmp)
        a = app.artifacts.create("Compteur", "html", HTML_APP)
        b = app.artifacts.new_version(a["id"], HTML_APP.replace("Ajouter", "Plus"), "libellé")
        self.assertEqual(b["version"], 2)
        same = app.artifacts.new_version(a["id"], b["content"], "rien")
        self.assertEqual(same["version"], 2)           # contenu identique : pas de version inutile
        c = app.artifacts.restore(a["id"], 1)
        self.assertEqual((c["version"], c["content"]), (3, HTML_APP))
        self.assertEqual([v["n"] for v in c["versions"]], [3, 2, 1])
        data, name = app.artifacts.export_html(a["id"])
        self.assertTrue(name.endswith(".html") and b"Compteur" in data and b"jarvis:true" not in data)
        z, zname = app.artifacts.export_zip([a["id"]], "Mes créations")
        self.assertTrue(zname.endswith(".zip") and z[:2] == b"PK")
        app.close()

    @unittest.skipUnless(HAS_PW, "Playwright absent")
    def test_runtime_check_finds_js_errors(self):
        ok_doc, _ = art.build_document("T", "html", HTML_APP, helper=False)
        bad_doc, _ = art.build_document("T", "html", BROKEN_APP, helper=False)
        r_ok, r_bad = art.runtime_check(ok_doc), art.runtime_check(bad_doc)
        self.assertTrue(r_ok["checked"], r_ok)
        self.assertEqual(r_ok["errors"], [])
        self.assertTrue(r_bad["checked"])
        self.assertTrue(any("inexistante" in e for e in r_bad["errors"]), r_bad)


# ============================================================================ navigateur
PAGE = """<!doctype html><html><head><title>Treuils électriques</title><meta name="description" content="Guide">
<script>alert('x')</script><style>body{color:red}</style></head><body>
<nav><a href="/menu">Menu du site</a></nav>
<header><p>Bandeau publicitaire</p></header>
<main><h1>Choisir un treuil</h1>
<p onclick="evil()">Un treuil électrique de <b>500 kg</b> convient à la plupart des ateliers. Le couple moteur dépend du
rayon du tambour et de la charge levée, ainsi que du rendement du réducteur choisi pour l'application.</p>
<p>Voir <a href="/fiche.pdf">la fiche technique</a> et <a href="javascript:evil()">ceci</a>.</p>
<img src="/img/treuil.png" alt="Treuil" width="300"><img src="/pixel.gif" width="1" height="1">
<iframe src="https://pub.example"></iframe>
<table><tr><th>Charge</th><th>Vitesse</th></tr><tr><td>500 kg</td><td>4 m/min</td></tr></table>
<form action="/envoyer"><input name="x"><button>Envoyer</button></form>
<p>Le rendement d'un réducteur à engrenages droits est souvent supérieur à 95 %, ce qui limite les pertes.</p>
</main><footer>Mentions légales</footer></body></html>"""


class BrowserTests(Base):
    def setUp(self):
        super().setUp()
        self.web = FakeWeb()
        self.web.pages["/treuil"] = ("text/html; charset=utf-8", PAGE.encode())
        self.web.pages["/autre"] = ("text/html", b"<html><head><title>Autre</title></head><body><p>Seconde page.</p></body></html>")
        self.web.pages["/fiche.pdf"] = ("application/pdf", b"%PDF-1.4 faux")
        self.web.pages["/outil.exe"] = ("application/octet-stream", b"MZ\x90\x00binaire")
        self.web.pages["/notice.zip"] = ("application/zip", b"PK\x03\x04contenu")
        self.web.pages["/robots.txt"] = ("text/plain", b"User-agent: *\nDisallow: /prive\n")
        self.web.pages["/prive"] = ("text/html", b"<html><body><p>Interdit aux robots.</p></body></html>")
        self.web.articles["Treuil"] = "Un treuil est un appareil de levage composé d'un tambour."

    def tearDown(self):
        self.web.stop()
        super().tearDown()

    def app(self, **kw):
        return studio_app(self.tmp, options={"allow_private": True,
                                                "wikipedia": Wikipedia(self.web.url + "/w/api.php", True), **kw},
                          browser_engine="lecture")

    def test_address_bar(self):
        self.assertEqual(classify_input("https://exemple.fr/a b"), ("search", "https://exemple.fr/a b"))
        self.assertEqual(classify_input("exemple.fr/page"), ("url", "https://exemple.fr/page"))
        self.assertEqual(classify_input("127.0.0.1:8080"), ("url", "http://127.0.0.1:8080"))
        self.assertEqual(classify_input("couple moteur treuil"), ("search", "couple moteur treuil"))
        self.assertEqual(classify_input(""), ("home", "jarvis:accueil"))

    def test_search_engine_google_by_default(self):
        # 0.9.1 : recherche de la barre d'adresse sur Google par défaut (mode Chromium),
        # DuckDuckGo seulement si choisi dans Réglages > Navigateur.
        self.assertEqual(next(iter(SEARCH_PAGES)), "google")
        app = self.app()
        self.assertEqual(app.settings.get("browser_search_engine"), "google")
        self.assertEqual(app.browser.state()["search_engine"], "google")
        urls = []
        app.browser.navigate = lambda tid, target, push=True: urls.append(target) or {}
        tab = app.browser.open()  # mode lecture : aucun onglet Chromium réel
        app.browser.get(tab["id"]).engine = "chromium"
        app.browser.search_in_tab(app.browser.get(tab["id"]), "recette crêpes")
        self.assertEqual(urls[-1], "https://www.google.com/search?q=recette+cr%C3%AApes")
        app.settings.update({"browser_search_engine": "duckduckgo"})
        app.browser.search_in_tab(app.browser.get(tab["id"]), "recette crêpes")
        self.assertEqual(urls[-1], "https://duckduckgo.com/?q=recette+cr%C3%AApes")
        app.settings.update({"browser_search_engine": "inconnu"})
        app.browser.search_in_tab(app.browser.get(tab["id"]), "test")
        self.assertEqual(urls[-1], "https://www.google.com/search?q=test")  # repli Google

    def test_reader_sanitizes_and_keeps_structure(self):
        d = read_html(PAGE, "https://site.fr/treuil", lambda u: "/media/p?u=" + u)
        h = d["html"]
        for bad in ("<script", "alert", "onclick", "<iframe", "<form", "<input", "Menu du site", "Bandeau",
                    "Mentions légales", "javascript:", "<style"):
            self.assertNotIn(bad, h, bad)
        self.assertIn('data-href="https://site.fr/fiche.pdf"', h)
        self.assertIn('src="/media/p?u=https://site.fr/img/treuil.png"', h)
        self.assertNotIn("pixel.gif", h)                  # pixel espion ignoré
        self.assertEqual(d["title"], "Treuils électriques")
        self.assertEqual(d["tables"][0], [["Charge", "Vitesse"], ["500 kg", "4 m/min"]])
        self.assertIn("500 kg", d["text"])

    def test_tabs_navigation_history_favorites(self):
        app = self.app()
        b = app.browser
        t = b.open(self.web.url + "/treuil")
        self.assertEqual((t["title"], t["kind"], t["engine"]), ("Treuils électriques", "page", "lecture"))
        self.assertIn("/media/p?u=", t["doc"]["html"])
        b.navigate(t["id"], self.web.url + "/autre")
        self.assertTrue(b.get(t["id"]).view()["can_back"])
        back = b.step(t["id"], -1)
        self.assertEqual(back["title"], "Treuils électriques")
        fwd = b.step(t["id"], 1)
        self.assertEqual(fwd["title"], "Autre")
        s = b.navigate(t["id"], "treuil levage")       # mode lecture : Wikipédia seulement, sans clé ni token
        self.assertEqual(s["kind"], "recherche")
        self.assertEqual(s["doc"]["results"][0]["title"], "Treuil — Wikipédia")
        self.assertEqual(s["doc"]["note"], "")
        hist = app.ws.history()
        self.assertTrue(any(h["title"] == "Autre" for h in hist))
        app.ws.add_favorite(self.web.url + "/treuil", "Treuils")
        self.assertEqual(app.ws.favorites()[0]["title"], "Treuils")
        pdf = b.navigate(t["id"], self.web.url + "/fiche.pdf")
        self.assertEqual(pdf["kind"], "fichier")
        b.close(t["id"])
        self.assertEqual(b.list(), [])
        app.close()

    def test_downloads_are_checked(self):
        app = self.app()
        b = app.browser
        with self.assertRaises(Exception) as e:
            b.download(self.web.url + "/outil.exe")
        self.assertIn(".exe", str(e.exception))
        r = b.download(self.web.url + "/notice.zip")
        self.assertEqual((r["kind"], r["title"]), ("telechargement", "notice.zip"))
        self.assertTrue((app.home / "telechargements" / "notice.zip").exists())
        app.close()

    def test_reader_search_is_wikipedia_only_and_local_network_refused(self):
        app = self.app()
        b = app.browser
        res, notes = b.search("treuil électrique")
        self.assertEqual([r["provider"] for r in res], ["Wikipédia"])
        self.assertEqual(notes, [])
        # sans allow_private, une adresse du réseau local est refusée (redirections comprises)
        from jarvis_core.webfetch import WebError, fetch
        with self.assertRaises(WebError):
            fetch(self.web.url + "/treuil", allow_private=False, timeout=5)
        app.close()

    def test_chromium_status_is_honest(self):
        # Playwright importable ne suffit pas à dire « prêt » : il faut un lancement réel réussi.
        ch = Chromium(Path(self.tmp), {})
        ch.installed = lambda: True
        self.assertEqual(ch.status()["state"], "a_verifier")
        self.assertFalse(ch.status()["verified"])
        ch.error = "Chromium indisponible : Edge introuvable"
        self.assertEqual(ch.status()["state"], "erreur")
        self.assertTrue(ch.available()[0])          # une erreur passée n'interdit pas de réessayer
        ch.error, ch.channel, ch._ctx = "", "msedge", object()
        ch.thread = threading.current_thread()
        st = ch.status()
        self.assertEqual((st["state"], st["verified"], st["channel_label"]), ("pret", True, "Microsoft Edge"))
        ch.installed = lambda: False
        self.assertEqual(ch.status()["state"], "absent")
        self.assertFalse(ch.available()[0])

    def test_chromium_fallback_is_visible_and_test_opens_real_page(self):
        app = self.app()
        b = app.browser
        b.chromium.installed = lambda: True
        def boom(tab_id, url=None):
            raise BrowserError("Edge ne démarre pas")
        b.chromium.new_page = boom
        t = b.open("", "chromium")                  # repli lecture, mais dit clairement (pas effacé par l'accueil)
        self.assertEqual(t["engine"], "lecture")
        self.assertIn("n'a pas démarré", t["error"])
        r = b.test_chromium(self.web.url + "/autre")
        self.assertFalse(r["ok"])
        # navigateur qui démarre : le test ouvre une vraie page et le dit
        b.chromium.new_page = lambda tab_id, url=None: {"url": "about:blank", "title": ""}
        b.chromium.goto = lambda tab_id, url: {"url": url, "title": "Autre"}
        b.chromium.channel = "msedge"
        r = b.test_chromium(self.web.url + "/autre")
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["tab"]["engine"], r["tab"]["kind"], r["tab"]["title"]), ("chromium", "page", "Autre"))
        self.assertIn("vérifié", r["message"])
        # précédent/suivant : la position dans l'historique suit le pas Chromium
        tab = b.get(r["tab"]["id"])
        tab.history, tab.pos = [self.web.url + "/treuil", self.web.url + "/autre"], 1
        b.chromium.history_step = lambda tab_id, step: {"url": self.web.url + "/treuil", "title": "Treuils électriques"}
        back = b.step(tab.id, -1)
        self.assertEqual((back["can_back"], back["can_forward"], back["title"]), (False, True, "Treuils électriques"))
        app.close()

    def test_tls_certificates_and_edge_first(self):
        # 0.9.3 : « unable to get local issuer certificate » chez Maxence.
        # Vérification toujours activée, racines publiques livrées en complément.
        import ssl
        import urllib.error
        from jarvis_core import tls
        ctx = tls.ssl_context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        bundle = Path(__file__).resolve().parent.parent / "jarvis_core" / "cacert.pem"
        self.assertGreater(bundle.read_text(encoding="utf-8").count("BEGIN CERTIFICATE"), 50)
        ssl.create_default_context().load_verify_locations(cafile=str(bundle))   # bundle lisible
        err = urllib.error.URLError(ssl.SSLCertVerificationError(
            "SSL certificate verify failed: unable to get local issuer certificate"))
        msg = tls.friendly_error(err)
        self.assertIn("vérifier l'identité du site", msg)
        self.assertIn("date et l'heure", msg)
        # Tous les téléchargements HTTPS passent par le contexte de Milo.
        root = Path(__file__).resolve().parent.parent
        for rel in ("jarvis_core/webfetch.py", "jarvis_core/updater.py", "jarvis_core/providers.py",
                    "jarvis_core/milo.py"):
            self.assertIn("https_opener", (root / rel).read_text(encoding="utf-8"), rel)
        # Edge déjà installé essayé par son chemin, sans téléchargement Chromium.
        ch = Chromium(Path(self.tmp), {})
        ch.system_browser = lambda channel: "C:/Edge/msedge.exe" if channel == "msedge" else None
        tried = []
        class FakeChromium:
            def launch_persistent_context(self, profile, **kw):
                tried.append(kw)
                if "executable_path" not in kw:
                    raise RuntimeError("channel introuvable")
                return object()
        class FakePw:
            chromium = FakeChromium()
        ch._launch(FakePw())
        self.assertEqual(ch.channel, "msedge")
        self.assertEqual(tried[-1].get("executable_path"), "C:/Edge/msedge.exe")
        # Le test navigateur dit la vraie cause, pas l'erreur du repli lecture.
        app = self.app()
        b = app.browser
        b.chromium.installed = lambda: True
        b.chromium.error = "Le navigateur internet n'a pas démarré sur ce PC."
        def boom(tab_id, url=None):
            raise BrowserError(b.chromium.error)
        b.chromium.new_page = boom
        r = b.test_chromium(self.web.url + "/autre")
        self.assertFalse(r["ok"])
        self.assertIn("n'a pas démarré", r["message"])
        self.assertNotIn("certificate", r["message"].lower())
        app.close()

    @unittest.skipUnless(HAS_PW, "Playwright absent")
    def test_chromium_engine_live(self):
        self.web.pages["/clic"] = ("text/html", (
            "<html><head><title>Clic</title></head><body style='margin:0'>"
            "<a href='/autre' style='display:block;width:400px;height:200px;background:#09f'>Aller</a></body></html>").encode())
        app = self.app()
        app.settings.update({"browser_engine": "chromium"})
        b = app.browser
        t = b.open(self.web.url + "/clic", "chromium")
        self.assertEqual((t["engine"], t["title"]), ("chromium", "Clic"))
        frame = b.chromium.frame(t["id"])
        self.assertEqual(frame[:3], b"\xff\xd8\xff")      # image JPEG du rendu réel
        info = b.chromium.input(t["id"], "click", x=100, y=100)
        wait(lambda: "/autre" in b.chromium.info(t["id"])["url"], 10)
        self.assertIn("Seconde page", b.page_content(t["id"])["text"])
        with self.assertRaises(Exception):
            b.chromium.input(t["id"], "key", key="Control+Alt+Delete; rm")
        app.close()


# ============================================================================ images
class Images(Base):
    def setUp(self):
        super().setUp()
        self.gi = FakeImages()

    def tearDown(self):
        self.gi.stop()
        super().tearDown()

    def app(self):
        app = studio_app(self.tmp)
        app.settings.update({"providers": {"gemini": {"base_url": self.gi.url, "enabled": False}}, "image_provider": "gemini"})
        app.keys.set("gemini", "cle-test")
        return app

    def test_cloudflare_free_provider(self):
        from jarvis_core import images as imgmod
        cf = FakeCloudflare()
        app = studio_app(self.tmp)
        self.assertFalse(app.images.available()[0])                      # rien de réglé : indisponible, et c'est dit
        self.assertIn("identifiant de compte", app.images.available()[1])
        app.settings.update({"image_provider": "cloudflare", "image_cf_account": cf.account, "image_cf_base": cf.url})
        app.keys.set("cloudflare", "jeton-cloudflare-de-test-0001")
        out = app.images.generate("une maison moderne au bord d'un lac", "3d", "paysage", "", 2)
        self.assertEqual(len(out["images"]), 2)
        path, ctype, fields, files = cf.calls[0]
        self.assertTrue(path.endswith("/ai/run/@cf/black-forest-labs/flux-2-klein-4b"))
        self.assertTrue(ctype.startswith("multipart/form-data"))
        self.assertEqual((fields["width"], fields["height"]), ("1024", "576"))
        self.assertIn("rendu 3D", fields["prompt"])
        self.assertEqual(out["images"][0]["meta"]["provider"], "cloudflare")
        # modification : l'image d'origine est réduite sous 512 px et envoyée comme input_image_0
        big = app.ws.add_file("image", png((9, 9, 9), 900, 700), "image/png", "grande", saved=True)
        app.images.edit(big["id"], "ajoute un arbre")
        _, _, f2, files2 = cf.calls[-1]
        self.assertIn("input_image_0", files2)
        self.assertLess(max(imgmod.png_size(files2["input_image_0"])), 512)
        # FLUX.1 [schnell] : JSON, et refus clair pour une modification
        app.settings.update({"image_cf_model": "@cf/black-forest-labs/flux-1-schnell"})
        app.images.generate("un logo", "logo", "carré")
        self.assertEqual(cf.calls[-1][2]["prompt"][:8], "un logo\n")
        with self.assertRaises(Exception) as e:
            app.images.edit(big["id"], "ajoute un arbre")
        self.assertIn("FLUX.2", str(e.exception))
        cf.exhausted = True
        with self.assertRaises(Exception) as e:
            app.images.generate("un logo", "logo", "carré")
        self.assertIn("Limite gratuite du jour", str(e.exception))
        app.keys.set("cloudflare", "mauvais-jeton-0000000000")
        cf.exhausted = False
        with self.assertRaises(Exception) as e:
            app.images.generate("un logo", "logo", "carré")
        self.assertIn("Jeton Cloudflare refusé", str(e.exception))
        cf.stop()
        app.close()

    def test_comfyui_local_provider(self):
        cu = FakeComfy()
        app = studio_app(self.tmp)
        app.settings.update({"image_provider": "comfyui", "image_comfy_url": cu.url})
        app.images.translate = lambda text: "modern wooden house by a lake, evening light, 3d render"
        self.assertEqual(app.images.adapter().list_models()[0], "dreamshaperXL_lightningDPMSDE.safetensors")
        out = app.images.generate("une maison moderne en bois au bord d'un lac", "3d", "paysage")
        wf = cu.prompts[0]
        kinds = {n["class_type"]: n["inputs"] for n in wf.values()}
        self.assertEqual(kinds["CheckpointLoaderSimple"]["ckpt_name"], "dreamshaperXL_lightningDPMSDE.safetensors")
        self.assertEqual(kinds["CLIPTextEncode"]["text"] if False else [n["inputs"]["text"] for n in wf.values()
                         if n["class_type"] == "CLIPTextEncode"][0], "modern wooden house by a lake, evening light, 3d render")
        self.assertEqual(kinds["KSampler"]["steps"], 6)                       # modèle « Lightning » : réglages rapides
        self.assertEqual((kinds["EmptyLatentImage"]["width"], kinds["EmptyLatentImage"]["height"]), (1024, 576))
        self.assertEqual(app.ws.resource_bytes(out["images"][0]["id"])[0][:4], b"\x89PNG")
        # modification : image envoyée à ComfyUI puis retravaillée (image vers image)
        app.images.edit(out["images"][0]["id"], "ajoute un ponton")
        wf2 = {n["class_type"]: n["inputs"] for n in cu.prompts[-1].values()}
        self.assertIn("LoadImage", wf2)
        self.assertEqual(wf2["KSampler"]["denoise"], 0.6)
        self.assertEqual(len(cu.uploads), 1)
        # SD 1.5 : résolution adaptée ; modèle absent : erreur claire de ComfyUI
        app.settings.update({"image_comfy_model": "v1-5-pruned-emaonly.safetensors"})
        app.images.generate("un chat", "libre", "carré")
        lat = {n["class_type"]: n["inputs"] for n in cu.prompts[-1].values()}["EmptyLatentImage"]
        self.assertEqual((lat["width"], lat["height"]), (768, 768))
        app.settings.update({"image_comfy_model": "absent.safetensors"})
        with self.assertRaises(Exception) as e:
            app.images.generate("un chat", "libre", "carré")
        self.assertIn("not in list", str(e.exception))
        app.settings.update({"image_comfy_model": ""})
        cu.oom = True
        with self.assertRaises(Exception) as e:
            app.images.generate("un chat", "libre", "carré")
        self.assertIn("mémoire vidéo insuffisante", str(e.exception))
        cu.stop()
        with self.assertRaises(Exception) as e:
            app.images.generate("un chat", "libre", "carré")
        self.assertIn("ouvrez ComfyUI", str(e.exception))
        app.close()

    def test_reference_shrink_without_pillow(self):
        from jarvis_core import images as imgmod
        saved = sys.modules.get("PIL")
        sys.modules["PIL"] = None              # simule un PC sans Pillow
        try:
            small = png((1, 2, 3), 300, 200)
            self.assertEqual(imgmod.shrink(small)[0], small)          # déjà assez petite : envoyée telle quelle
            with self.assertRaises(imgmod.ImageError) as e:
                imgmod.shrink(png((1, 2, 3), 900, 700))
            self.assertIn("Installer Pillow", str(e.exception))
            self.assertFalse(imgmod.pillow_installed())
        finally:
            if saved is None:
                sys.modules.pop("PIL", None)
            else:
                sys.modules["PIL"] = saved

    def test_generate_edit_and_upload(self):
        app = self.app()
        im = app.images
        out = im.generate("Milo, génère-moi une maison moderne", "3d", "paysage", "2K", 2)
        self.assertEqual(len(out["images"]), 2)
        body = self.gi.bodies[0]
        self.assertTrue(self.gi.paths[0].endswith("/models/gemini-3.1-flash-image:generateContent"))
        self.assertEqual(body["generationConfig"]["responseFormat"]["image"], {"aspectRatio": "16:9", "imageSize": "2K"})
        self.assertIn("rendu 3D", body["contents"][0]["parts"][0]["text"])
        self.assertNotIn("Milo,", body["contents"][0]["parts"][0]["text"])
        r = out["images"][0]
        self.assertEqual((r["kind"], r["saved"], r["meta"]["aspect"]), ("image", 0, "16:9"))
        self.assertEqual(app.ws.resource_bytes(r["id"])[0][:4], b"\x89PNG")
        ed = im.edit(r["id"], "ajoute un arbre dans le jardin")
        eb = self.gi.bodies[-1]["contents"][0]["parts"]
        self.assertIn("inline_data", eb[1])                       # l'image d'origine est envoyée au modèle
        self.assertIn("ajoute un arbre", eb[0]["text"])
        self.assertEqual(ed["images"][0]["meta"]["parent"], r["id"])
        app.ws.update_resource(r["id"], {"saved": True})
        self.assertEqual([x["id"] for x in app.ws.resources("image", saved=True)], [r["id"]])
        up = im.upload(png((200, 10, 10)), "photo.png")
        self.assertEqual(up["meta"]["origin"], "importée")
        with self.assertRaises(Exception):
            im.upload(b"pas une image", "x.png")
        app.close()

    def test_legacy_config_errors_and_missing_key(self):
        app = self.app()
        self.gi.legacy_only = True
        out = app.images.generate("un logo pour mon projet", "logo", "carré")
        self.assertEqual(len(out["images"]), 1)
        self.assertIn("imageConfig", self.gi.bodies[-1]["generationConfig"])   # repli sur l'ancien format
        self.gi.legacy_only = False
        self.gi.block = "IMAGE_SAFETY"
        with self.assertRaises(Exception) as e:
            app.images.generate("une image", "libre", "carré")
        self.assertIn("refusé", str(e.exception))
        self.gi.block = None
        self.gi.fail = (429, "Quota exceeded")
        with self.assertRaises(Exception) as e:
            app.images.generate("une image", "libre", "carré")
        self.assertIn("facturation", str(e.exception))
        app.keys.set("gemini", "")
        self.assertFalse(app.images.available()[0])
        app.close()


# ============================================================================ artefacts : service interne
class ArtifactService(Base):
    def test_generate_and_edit_without_missions(self):
        def script(b):
            txt = blob(b)
            if "Tu crées un ARTEFACT" in txt:
                return "TITRE: Compteur de levage\nTYPE: html\n```html\n" + HTML_APP + "\n```"
            if "Tu modifies un artefact" in txt:
                return ('<<<<<<< CHERCHER\n<h1 id="titre">Compteur</h1>\n=======\n'
                        '<h1 id="titre">Compteur rouge</h1>\n>>>>>>> REMPLACER')
            return "Réponse simple."
        f = self.fake("anthropic", script)
        app = studio_app(self.tmp, {"anthropic": f}, default_model="anthropic:modele-a")
        a = app.artifacts.generate("anthropic:modele-a", "Un compteur de levage")
        self.assertEqual((a["title"], a["version"]), ("Compteur de levage", 1))
        out = app.artifacts.edit("anthropic:modele-a", a["id"], "Mets le titre en rouge")
        self.assertEqual(out["version"], 2)
        self.assertIn("Compteur rouge", out["content"])
        app.close()


class Http(Base):
    def test_sandbox_media_events_and_routes(self):
        app = studio_app(self.tmp)
        httpd = serve(app, 0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        H = {"X-Milo-Token": app.token, "Content-Type": "application/json"}
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method, path, body=None, headers=H):
            req = urllib.request.Request(base + path, json.dumps(body).encode() if body is not None else None,
                                         headers, method=method)
            try:
                with op.open(req, timeout=20) as r:
                    return r.status, r.headers, r.read()
            except urllib.error.HTTPError as e:
                return e.code, e.headers, e.read()
        a = app.artifacts.create("Compteur", "html", HTML_APP)
        self.assertEqual(call("GET", "/api/artifacts")[0], 404)      # bibliothèque autonome retirée (0.9.0)
        self.assertEqual(call("POST", "/api/artifacts", {"title": "X", "kind": "html", "content": HTML_APP})[0], 404)
        self.assertEqual(call("GET", "/api/images")[0], 404)         # galerie autonome retirée
        self.assertEqual(call("GET", "/api/missions")[0], 404)
        self.assertEqual(call("GET", "/api/tools")[0], 404)
        st, _, raw = call("GET", f"/api/artifacts/{a['id']}")
        url = json.loads(raw)["sandbox_url"]
        st, hd, body = call("GET", url, headers={})
        self.assertEqual(st, 200)
        self.assertIn("sandbox allow-scripts", hd["Content-Security-Policy"])
        self.assertIn("connect-src 'none'", hd["Content-Security-Policy"])
        self.assertNotIn("allow-same-origin", hd["Content-Security-Policy"])
        self.assertEqual(call("GET", url.replace("s=", "s=x"), headers={})[0], 403)
        r = app.ws.add_file("image", png(), "image/png", "img")
        st, hd, body = call("GET", r["src"], headers={})
        self.assertEqual((st, hd["Content-Type"], body[:4]), (200, "image/png", b"\x89PNG"))
        self.assertEqual(call("GET", f"/media/r/{r['id']}?s=faux", headers={})[0], 403)
        self.assertEqual(call("GET", "/api/projects", headers={})[0], 401)
        st, _, raw = call("POST", "/api/projects", {"name": "Robot", "objective": "Bras SCARA"})
        pid = json.loads(raw)["id"]
        st, _, raw = call("PATCH", f"/api/artifacts/{a['id']}", {"project_id": pid, "content": HTML_APP + "<!-- v2 -->"})
        self.assertEqual(json.loads(raw)["version"], 2)
        st, _, raw = call("GET", f"/api/projects/{pid}")
        self.assertEqual(json.loads(raw)["counts"]["artifacts"], 1)
        st, hd, raw = call("GET", f"/api/artifacts/{a['id']}/export?format=html")
        self.assertIn("attachment", hd["Content-Disposition"])
        st, hd, raw = call("GET", f"/api/projects/{pid}/export")
        self.assertEqual(raw[:2], b"PK")
        # flux d'événements : la création d'un artefact arrive aux abonnés
        got = []

        def listen():
            req = urllib.request.Request(base + "/api/events?since=0", headers=H)
            with op.open(req, timeout=20) as resp:
                for line in resp:
                    if line.startswith(b"data:") and b'"artifact"' in line:
                        got.append(json.loads(line[5:]))
                        return
        th = threading.Thread(target=listen, daemon=True)
        th.start()
        th.join(10)
        self.assertTrue(got and got[0]["topic"] == "artifact")
        st, _, raw = call("GET", "/api/studio")
        studio = json.loads(raw)
        self.assertIn("images", studio)
        self.assertNotIn("tools", studio)
        self.assertNotIn("agents", studio)
        httpd.shutdown()
        httpd.server_close()
        app.close()


if __name__ == "__main__":
    unittest.main()
