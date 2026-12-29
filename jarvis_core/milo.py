"""Milo — mode « chef de projet » local, sans consommation de tokens pour Milo lui-même.

Principe (demandé par Maxence) :
- Milo calcule sur le PC : compréhension, découpage en tâches, répartition entre IA,
  choix du niveau de modèle et contrôle des coûts se font en local (petit modèle
  Ollama si disponible, sinon règles heuristiques). Aucun token n'est consommé par
  cette partie.
- Seules les tâches envoyées aux IA externes (Qwen, GPT, Gemini, Claude) consomment
  leurs tokens. Milo leur envoie des briefs courts, jamais tout l'historique.
- Pour chaque tâche, Milo choisit le modèle le moins coûteux capable de réussir
  (petit modèle pour l'action facile, haut de gamme pour la grosse tâche), vérifie
  le résultat et monte d'un niveau seulement si c'est insuffisant (escalade).
- Budgets plafonds par projet et par fournisseur, validation de l'utilisateur avant
  les étapes coûteuses, journal des coûts.

L'ancien routage automatique de Milo (mots-clés -> modèle associé dans les
réglages) est désactivé par défaut : voir ``milo_legacy_auto_route`` dans config.py
et Brain.pick_model. Le nouveau moteur est ici.

Accès distant : une file d'ordres authentifiée (jeton stocké dans le coffre de
clés, donc chiffré DPAPI sous Windows) permet à Muse, depuis le téléphone de
Maxence, de transmettre un ordre à Milo sur son PC via un réseau privé type
Tailscale. Le serveur distant est désactivé par défaut et lié à 127.0.0.1 par
défaut : il n'est jamais exposé publiquement sans réglage explicite.
"""
import base64
import hashlib
import json
import mimetypes
import re
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

# ---------------------------------------------------------------- types de tâches
TASK_TYPES = {
    "architecture": "Architecture et cadrage",
    "code": "Code",
    "design": "Graphismes et design",
    "image": "Images",
    "longdoc": "Longs documents et analyse",
    "review": "Revue et problèmes difficiles",
    "writing": "Rédaction",
    "research": "Recherche et synthèse",
    "general": "Général",
}

# Répartition par défaut selon les forces des IA (configurable : milo_routing).
DEFAULT_ROUTING = {
    "architecture": ["anthropic", "openai", "qwen", "gemini", "ollama"],
    "code": ["qwen", "anthropic", "openai", "gemini", "ollama"],
    "design": ["openai", "gemini", "anthropic", "qwen", "ollama"],
    "image": ["gemini", "openai", "qwen", "anthropic", "ollama"],
    "longdoc": ["gemini", "anthropic", "qwen", "openai", "ollama"],
    "review": ["anthropic", "openai", "qwen", "gemini", "ollama"],
    "writing": ["openai", "anthropic", "gemini", "qwen", "ollama"],
    "research": ["gemini", "openai", "anthropic", "qwen", "ollama"],
    "general": ["qwen", "gemini", "openai", "anthropic", "ollama"],
}

# Mode gratuit (défaut) : local illimité + paliers gratuits seulement.
# Claude (anthropic) et ChatGPT (openai) sont en pause : jamais appelés,
# aucune escalade vers un modèle payant, budget 0.
FREE_ROUTING = {
    "architecture": ["ollama", "gemini", "qwen"],
    "code": ["qwen", "ollama", "gemini"],
    "design": ["gemini", "ollama", "qwen"],
    "image": ["gemini", "ollama", "qwen"],
    "longdoc": ["gemini", "ollama", "qwen"],
    "review": ["ollama", "gemini", "qwen"],
    "writing": ["gemini", "ollama", "qwen"],
    "research": ["gemini", "ollama", "qwen"],
    "general": ["ollama", "gemini", "qwen"],
}
# Modèles gratuits autorisés par fournisseur (None = tous, cas du local).
FREE_MODELS = {
    "ollama": None,
    "gemini": ["gemini-helium", "gemini-4-helium"],
    "qwen": ["qwen-flash", "qwen-turbo"],
}
FREE_PROVIDERS = tuple(FREE_MODELS)


def free_models(provider, models):
    """Ne garde que les modèles gratuits du fournisseur (liste vide si payant)."""
    allowed = FREE_MODELS.get(provider, [])
    if allowed is None:
        return list(models or [])
    return [m for m in (models or []) if m.lower() in allowed]


# Niveaux et prix approximatifs (USD par million de tokens entrée/sortie).
# Table volontairement simple et configurable (milo_prices) : les tarifs réels
# évoluent, vérifiez-les chez chaque fournisseur. Motif = sous-chaîne du nom
# de modèle, cherchée dans l'ordre ; premier motif qui correspond gagne.
DEFAULT_PRICES = {
    "anthropic": [
        ["opus", 3, 15.0, 75.0],
        ["sonnet", 2, 3.0, 15.0],
        ["haiku", 1, 0.8, 4.0],
    ],
    "openai": [
        ["nano", 1, 0.05, 0.4],
        ["mini", 1, 0.25, 2.0],
        ["o3", 3, 2.0, 8.0],
        ["gpt-5", 3, 1.25, 10.0],
        ["gpt-4.1", 2, 2.0, 8.0],
        ["gpt-4o", 2, 2.5, 10.0],
    ],
    "gemini": [
        ["flash-lite", 1, 0.1, 0.4],
        ["flash", 1, 0.3, 2.5],
        ["pro", 3, 1.25, 10.0],
    ],
    "qwen": [
        ["qwen-flash", 1, 0.05, 0.4],
        ["qwen-turbo", 1, 0.05, 0.2],
        ["qwen-plus", 2, 0.4, 1.2],
        ["qwen-max", 3, 1.6, 6.4],
        ["qwen3-coder", 2, 0.3, 1.5],
    ],
    "ollama": [["", 1, 0.0, 0.0]],
}
# Modèle inconnu : niveau moyen, prix prudents (on préfère surestimer).
UNKNOWN_TIER, UNKNOWN_PRICE = 2, (2.0, 8.0)

DIFFICULTY_TOKENS = {  # (entrée, sortie) estimés par tâche selon la difficulté
    "facile": (800, 600),
    "moyenne": (2000, 1500),
    "difficile": (5000, 4000),
}
DIFFICULTY_TIER = {"facile": 1, "moyenne": 2, "difficile": 3}

_HARD = re.compile(r"\b(architecture|refonte|migration|optimis|performance|sécurité|securite|"
                   r"algorithme|complexe|critique|production|temps réel|temps reel|"
                   r"multi|complet|entièrement|entierement)\b", re.I)
_EASY = re.compile(r"\b(petit|simple|rapide|court|résume|resume|traduis|reformule|"
                   r"corrige|liste|titre|slogan)\b", re.I)


def model_tier_price(provider, model, prices=None):
    """(niveau 1-3, prix entrée, prix sortie) approximatifs d'un modèle."""
    table = (prices or DEFAULT_PRICES).get(provider, [])
    name = (model or "").lower()
    for pattern, tier, pin, pout in table:
        if pattern in name:
            return int(tier), float(pin), float(pout)
    if provider == "ollama":
        return 1, 0.0, 0.0
    return UNKNOWN_TIER, UNKNOWN_PRICE[0], UNKNOWN_PRICE[1]


def estimate_cost(provider, model, difficulty, prices=None):
    """Coût estimé (USD) d'une tâche, d'après les tokens typiques de sa difficulté."""
    _, pin, pout = model_tier_price(provider, model, prices)
    tin, tout = DIFFICULTY_TOKENS.get(difficulty, DIFFICULTY_TOKENS["moyenne"])
    return round((tin * pin + tout * pout) / 1_000_000, 6)


def assess_difficulty(text, task_type="general"):
    """Difficulté heuristique locale : facile / moyenne / difficile."""
    t = text or ""
    score = 0
    if len(t) > 600:
        score += 1
    if len(t) > 1500:
        score += 1
    if _HARD.search(t):
        score += 2
    if task_type in ("architecture", "review"):
        score += 1
    if _EASY.search(t) and len(t) < 300:
        score -= 1
    if score >= 2:
        return "difficile"
    if score <= -1:
        return "facile"
    return "moyenne"


def choose_model(provider, models, difficulty, prices=None, min_tier=None, avoid=()):
    """Le modèle le moins coûteux du fournisseur au niveau visé (ou au-dessus).

    Si aucun modèle n'atteint le niveau visé, prend le plus haut disponible.
    Renvoie (modèle, niveau, coût estimé) ou None si la liste est vide.
    """
    models = [m for m in (models or []) if m not in set(avoid or ())]
    if not models:
        return None
    target = min_tier or DIFFICULTY_TIER.get(difficulty, 2)
    cands = []
    for m in models:
        tier, pin, pout = model_tier_price(provider, m, prices)
        cands.append((m, tier, estimate_cost(provider, m, difficulty, prices)))
    enough = [c for c in cands if c[1] >= target]
    if enough:
        # moins coûteux d'abord ; à coût égal, niveau le plus proche de la cible
        return min(enough, key=lambda c: (c[2], c[1]))
    return max(cands, key=lambda c: (c[1], -c[2]))


def heuristic_plan(idea):
    """Découpage par règles, 100 % local, quand aucun modèle Ollama n'est là."""
    text = (idea or "").strip()
    low = text.lower()
    tasks = []

    def add(type_, title, brief, depends=()):
        tasks.append({"id": f"t{len(tasks) + 1}", "type": type_, "title": title,
                      "brief": brief, "depends_on": list(depends)})

    complex_ = len(text) > 200 or bool(_HARD.search(text))
    if complex_:
        add("architecture", "Cadrage et architecture",
            f"Propose l'architecture et le plan de réalisation pour : {text}. "
            "Sois concret et bref : composants, choix techniques, ordre de réalisation.")
    code = bool(re.search(r"\b(application|app|site|logiciel|programme|script|jeu|outil|"
                          r"automatisation|bot|api|code|développ|developp|créer|creer|faire)\b", low))
    design = bool(re.search(r"\b(design|graphis|interface|logo|charte|maquette|ui|ux|style)\b", low))
    image = bool(re.search(r"\b(image|illustration|visuel|affiche|photo|dessin|icône|icone)\b", low))
    writing = bool(re.search(r"\b(texte|article|rédige|redige|contenu|présentation|presentation|"
                             r"documentation|guide)\b", low))
    research = bool(re.search(r"\b(recherche|étude|etude|compare|marché|marche|veille|analyse)\b", low))
    first = tasks[0]["id"] if tasks else None
    dep = (first,) if first else ()
    if research:
        add("research", "Recherche et synthèse",
            f"Recherche et synthétise les informations utiles pour : {text}. Sources et points clés, brièvement.", dep)
    if design:
        add("design", "Graphismes et design",
            f"Propose le design (structure, couleurs, typographies, écrans) pour : {text}.", dep)
    if image:
        add("image", "Visuels",
            f"Décris précisément les visuels à produire pour : {text} "
            "(prompts d'image prêts à l'emploi, un par visuel).", dep)
    if code or not (design or image or writing or research):
        add("code", "Réalisation (code)",
            f"Réalise le code pour : {text}. Code complet et fonctionnel, "
            "avec de brèves explications d'installation et d'utilisation.", dep)
    if writing:
        add("writing", "Rédaction",
            f"Rédige les textes nécessaires pour : {text}. Ton clair et direct.", dep)
    prev = [t["id"] for t in tasks]
    add("review", "Revue finale",
        f"Relis l'ensemble du travail produit pour : {text}. "
        "Signale les erreurs, incohérences et manques, puis donne la version corrigée des points critiques.",
        prev)
    return tasks


PLAN_PROMPT = """Tu es Milo, chef de projet local. Découpe l'idée ci-dessous en 3 à 7 tâches concrètes.
Types possibles : architecture, code, design, image, longdoc, review, writing, research, general.
Réponds UNIQUEMENT par un tableau JSON :
[{"type":"code","title":"...","brief":"ordre court et précis pour l'IA qui fera la tâche","depends_on":[]}]
depends_on contient les numéros (1, 2, ...) des tâches à terminer avant. La dernière tâche est une revue.
Idée : {idea}"""


def _parse_plan(raw):
    a, b = (raw or "").find("["), (raw or "").rfind("]")
    if a < 0 or b <= a:
        return None
    try:
        items = json.loads(raw[a:b + 1])
    except ValueError:
        return None
    tasks = []
    for i, it in enumerate(items):
        if not isinstance(it, dict) or not str(it.get("brief") or "").strip():
            continue
        type_ = it.get("type") if it.get("type") in TASK_TYPES else "general"
        deps = [f"t{int(d)}" for d in (it.get("depends_on") or [])
                if str(d).isdigit() and 1 <= int(d) <= i]
        tasks.append({"id": f"t{len(tasks) + 1}", "type": type_,
                      "title": str(it.get("title") or TASK_TYPES[type_])[:120],
                      "brief": str(it["brief"])[:2000], "depends_on": deps})
    return tasks or None


_HTML_FENCE = re.compile(r"```(?:html|htm)\s*\n(.*?)```", re.IGNORECASE | re.DOTALL)
_HTML_DOC = re.compile(r"(<!doctype\s+html.*?</html\s*>|<html[\s>].*?</html\s*>)",
                       re.IGNORECASE | re.DOTALL)


def extract_html_documents(text):
    """Pages HTML complètes contenues dans une réponse d'IA.

    Cherche d'abord les blocs ```html, puis un document complet
    (<!doctype html>…</html> ou <html>…</html>) hors bloc. Les fragments
    sans balise html fermante sont ignorés : l'aperçu vivant ne montre que
    des sites entiers. Renvoie la liste des documents, sans doublon.
    """
    docs, seen = [], set()
    for candidate in _HTML_FENCE.findall(text or ""):
        m = _HTML_DOC.search(candidate)
        doc = (m.group(1) if m else candidate).strip()
        if "</html" not in doc.lower():
            continue
        key = hashlib.sha256(doc.encode("utf-8")).hexdigest()
        if key not in seen:
            seen.add(key)
            docs.append(doc)
    if not docs:
        m = _HTML_DOC.search(text or "")
        if m:
            docs.append(m.group(1).strip())
    return docs


class Milo:
    """Moteur chef de projet : planification locale, répartition, budgets, exécution.

    ``brain`` fournit les modèles disponibles et les appels (Brain.complete).
    ``home`` est le dossier de données : les projets vivent dans home/milo_projects.
    """

    def __init__(self, settings, keys, brain, home: Path):
        self.settings, self.keys, self.brain = settings, keys, brain
        self.dir = Path(home) / "milo_projects"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._running = set()

    # ------------------------------------------------------------------ réglages
    def free_mode(self):
        return self.settings.get("milo_free_mode", True) is not False

    def _routing(self):
        if self.free_mode():
            return {k: list(v) for k, v in FREE_ROUTING.items()}
        routing = dict(DEFAULT_ROUTING)
        for type_, prefs in (self.settings.get("milo_routing") or {}).items():
            if type_ in routing and isinstance(prefs, list) and prefs:
                routing[type_] = [str(p) for p in prefs]
        return routing

    def _prices(self):
        prices = {k: list(v) for k, v in DEFAULT_PRICES.items()}
        for pid, rows in (self.settings.get("milo_prices") or {}).items():
            if isinstance(rows, list) and rows:
                prices[pid] = rows
        return prices

    def _local_ref(self):
        """Modèle Ollama local pour planifier sans token, ou '' s'il n'y en a pas."""
        avail = [r for r in self.brain.available() if r.startswith("ollama:")]
        if not avail:
            return ""
        util = self.settings.get("utility_model") or ""
        return util if util in avail else avail[0]

    # ------------------------------------------------------------------ apprentissage local
    # Pas de fine-tuning en v1 : Milo journalise ses décisions, Maxence donne un
    # retour simple (bien / pas bien), et des règles transparentes ajustent le
    # routage. Les données restent sur le PC et permettront d'améliorer Milo ensuite.
    @property
    def journal_path(self):
        return self.dir / "journal.jsonl"

    def _journal(self, event):
        event = {"at": time.time(), **event}
        with self._lock:
            with self.journal_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")

    def journal(self, limit=1000):
        if not self.journal_path.is_file():
            return []
        out = []
        for line in self.journal_path.read_text(encoding="utf-8").splitlines()[-limit:]:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def learning(self):
        """Statistiques et ajustements déduits de l'historique (transparents)."""
        stats, escalations = {}, {}
        for e in self.journal():
            if e.get("kind") == "attempt":
                key = (e.get("type"), e.get("provider"), e.get("model"))
                st = stats.setdefault(key, {"attempts": 0, "failures": 0, "cost_usd": 0.0})
                st["attempts"] += 1
                st["failures"] += 0 if e.get("ok") else 1
                st["cost_usd"] = round(st["cost_usd"] + float(e.get("cost_usd") or 0), 6)
                if e.get("escalated"):
                    k2 = (e.get("type"), e.get("difficulty"))
                    escalations[k2] = escalations.get(k2, 0) + 1
            elif e.get("kind") == "feedback" and e.get("rating") == "pas bien":
                key = (e.get("type"), e.get("provider"), e.get("model"))
                st = stats.setdefault(key, {"attempts": 0, "failures": 0, "cost_usd": 0.0})
                st["failures"] += 1  # un « pas bien » compte comme un échec du modèle
        avoid, notes = {}, []
        for (type_, provider, model), st in stats.items():
            if st["attempts"] >= 3 and st["failures"] * 2 >= st["attempts"]:
                avoid.setdefault((type_, provider), []).append(model)
                notes.append(f"{model} évité pour les tâches « {type_} » : "
                             f"{st['failures']} échec(s) sur {st['attempts']} essai(s).")
        tier_bonus = {}
        for (type_, difficulty), n in escalations.items():
            if n >= 2:
                tier_bonus[(type_, difficulty)] = 1
                notes.append(f"Niveau de départ relevé pour « {type_} » ({difficulty}) : "
                             f"{n} escalade(s) passée(s).")
        return {"stats": [{"type": k[0], "provider": k[1], "model": k[2], **v}
                          for k, v in sorted(stats.items())],
                "avoid": {f"{k[0]}|{k[1]}": v for k, v in avoid.items()},
                "tier_bonus": {f"{k[0]}|{k[1]}": v for k, v in tier_bonus.items()},
                "notes": notes}

    def feedback(self, pid, task_id, rating):
        """Retour simple de Maxence sur une tâche : « bien » ou « pas bien »."""
        if rating not in ("bien", "pas bien"):
            raise ValueError("Retour attendu : « bien » ou « pas bien ».")
        project = self.get(pid)
        if not project:
            raise ValueError("Projet Milo introuvable.")
        task = next((t for t in project["tasks"] if t["id"] == task_id), None)
        if not task:
            raise ValueError("Tâche introuvable.")
        task["feedback"] = rating
        self._save(project)
        self._journal({"kind": "feedback", "project": pid, "task": task_id,
                       "type": task["type"], "difficulty": task["difficulty"],
                       "provider": task["provider"], "model": task["model"],
                       "rating": rating})
        return project

    # ------------------------------------------------------------------ planification
    def plan(self, idea):
        """Plan local (Ollama ou règles) + répartition + estimation. Aucun token externe."""
        idea = (idea or "").strip()
        if len(idea) < 4:
            raise ValueError("Décrivez l'idée du projet en quelques mots.")
        tasks, planner = None, "règles locales (sans token)"
        local = self._local_ref()
        if local:
            try:
                raw = self.brain.complete(
                    local, "Tu réponds uniquement en JSON valide.",
                    [{"role": "user", "content": PLAN_PROMPT.format(idea=idea[:2000])}],
                    max_tokens=1200, temperature=0.2)
                tasks = _parse_plan(raw)
                if tasks:
                    planner = f"modèle local {local.split(':', 1)[1]} (sans token)"
            except Exception:
                tasks = None  # repli silencieux sur les règles
        if not tasks:
            tasks = heuristic_plan(idea)
        avail = {}
        for ref in self.brain.available():
            pid, model = ref.split(":", 1)
            avail.setdefault(pid, []).append(model)
        if self.free_mode():
            avail = {pid: free_models(pid, ms) for pid, ms in avail.items()}
        routing, prices = self._routing(), self._prices()
        learned = self.learning()
        total = 0.0
        for t in tasks:
            t["difficulty"] = assess_difficulty(t["brief"] + " " + idea, t["type"])
            t["status"] = "à faire"
            t["attempts"] = []
            t["result"] = ""
            t["cost_usd"] = 0.0
            chosen = None
            bonus = learned["tier_bonus"].get(f"{t['type']}|{t['difficulty']}", 0)
            for pid in routing.get(t["type"], DEFAULT_ROUTING["general"]):
                chosen = choose_model(pid, avail.get(pid, []), t["difficulty"], prices,
                                      min_tier=min(3, DIFFICULTY_TIER[t["difficulty"]] + bonus),
                                      avoid=learned["avoid"].get(f"{t['type']}|{pid}", ()))
                if chosen:
                    t["provider"], t["model"], t["tier"] = pid, chosen[0], chosen[1]
                    t["estimate_usd"] = 0.0 if self.free_mode() else chosen[2]
                    break
            if not chosen:
                t["provider"], t["model"], t["tier"], t["estimate_usd"] = "", "", 0, 0.0
                t["status"] = "bloquée"
                t["error"] = "Aucune IA disponible pour cette tâche (clé manquante ou Ollama arrêté)."
            total += t.get("estimate_usd", 0.0)
        return {"idea": idea, "planner": planner, "tasks": tasks,
                "learning_notes": learned["notes"],
                "free_mode": self.free_mode(),
                "estimate_usd": 0.0 if self.free_mode() else round(total, 6),
                "budget_usd": 0.0 if self.free_mode() else float(self.settings.get("milo_budget_project_usd", 5.0) or 0)}

    # ------------------------------------------------------------------ persistance
    def _path(self, pid):
        return self.dir / f"{pid}.json"

    def _save(self, project):
        project["updated"] = time.time()
        tmp = self._path(project["id"]).with_suffix(".tmp")
        tmp.write_text(json.dumps(project, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._path(project["id"]))
        self._write_workspace(project)

    def _write_workspace(self, project):
        """Espace projet local : un fichier par tâche terminée + résumé."""
        ws = self.dir / project["id"]
        ws.mkdir(exist_ok=True)
        lines = [f"# {project['idea']}", "",
                 f"État : {project['status']} · coût estimé {project['estimate_usd']:.4f} $ · "
                 f"coût réel journalisé {project.get('spent_usd', 0):.4f} $", ""]
        for t in project["tasks"]:
            lines.append(f"- [{t['status']}] {t['title']} — {t['provider']}:{t['model']} "
                         f"({t['difficulty']}, niveau {t['tier']})")
            if t.get("result"):
                (ws / f"{t['id']}-{t['type']}.md").write_text(
                    f"# {t['title']}\n\n{t['result']}\n", encoding="utf-8")
        # Sites produits par les IA : chaque page HTML complète devient un
        # vrai fichier de l'espace projet (index.html, puis site-2.html…),
        # listé et prévisualisable dans la vue globale. Un fichier existant
        # différent n'est jamais écrasé : on écrit à côté, sous un autre nom.
        site_no = 0
        for t in project["tasks"]:
            for doc in extract_html_documents(t.get("result") or ""):
                site_no += 1
                preferred = "index.html" if site_no == 1 else f"site-{site_no}.html"
                self._write_html_file(ws, preferred, doc)
        (ws / "resume.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    @staticmethod
    def _write_html_file(ws, preferred, content):
        """Écrit un site dans l'espace projet sans écraser un fichier différent."""
        stem, suffix = Path(preferred).stem, Path(preferred).suffix
        for n in range(1, 100):
            name = preferred if n == 1 else f"{stem}-{n}{suffix}"
            target = ws / name
            if not target.exists():
                target.write_text(content, encoding="utf-8")
                return name
            if target.read_text(encoding="utf-8", errors="replace") == content:
                return name
        return None

    # ------------------------------------------------------------------ vue globale
    # Tout ce que les IA produisent est regroupé dans l'espace du projet
    # (milo_projects/<id>/) et relu ici en lecture seule pour l'interface :
    # liste des projets, détail (plan, résultats, coûts), résumé et fichiers.
    IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".avif"}
    TEXT_EXTS = {".md", ".txt", ".html", ".htm", ".css", ".js", ".ts", ".tsx", ".py",
                 ".json", ".csv", ".xml", ".svg", ".yml", ".yaml", ".toml", ".ini",
                 ".bat", ".ps1", ".sh", ".sql", ".log"}

    @staticmethod
    def _safe_id(pid):
        pid = str(pid or "")
        return pid if re.fullmatch(r"[\w-]+", pid) else None

    def get(self, pid):
        pid = self._safe_id(pid)
        if not pid:
            return None
        p = self._path(pid)
        if not p.is_file():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            return None

    @staticmethod
    def _progress(tasks):
        tasks = tasks or []
        done = sum(1 for t in tasks if str(t.get("status", "")).startswith("terminée"))
        total = len(tasks)
        return {"done": done, "total": total,
                "percent": round(100 * done / total) if total else 0}

    def _summary(self, d):
        out = {k: d.get(k) for k in ("id", "idea", "status", "created", "updated",
                                     "estimate_usd", "spent_usd", "source")}
        out["progress"] = self._progress(d.get("tasks"))
        return out

    def _orphan(self, ws: Path):
        """Projet présent sur le disque sans fichier JSON (ancien format) : on le
        montre quand même, sans migration, à partir de son dossier."""
        resume = ws / "resume.md"
        idea = ws.name
        if resume.is_file():
            for line in resume.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("# "):
                    idea = line[2:].strip() or idea
                    break
        st = ws.stat()
        return {"id": ws.name, "idea": idea, "status": "archivé (fichiers seuls)",
                "created": st.st_ctime, "updated": st.st_mtime, "estimate_usd": 0.0,
                "spent_usd": 0.0, "source": "disque", "tasks": [], "planner": ""}

    def list_projects(self):
        """Tous les projets, du plus récent au plus ancien, avec avancement et coût."""
        out, seen = [], set()
        for p in self.dir.glob("*.json"):
            if p.name == "journal.jsonl":
                continue
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue
            if not isinstance(d, dict) or not d.get("id"):
                continue
            seen.add(d["id"])
            out.append(self._summary(d))
        for ws in self.dir.iterdir():
            if ws.is_dir() and ws.name not in seen and self._safe_id(ws.name):
                out.append(self._summary(self._orphan(ws)))
        out.sort(key=lambda d: -(d.get("updated") or d.get("created") or 0))
        return out

    def _workspace(self, pid):
        pid = self._safe_id(pid)
        return (self.dir / pid) if pid else None

    def project_files(self, pid):
        """Fichiers regroupés dans l'espace du projet (résumé d'abord)."""
        ws = self._workspace(pid)
        if not ws or not ws.is_dir():
            return []
        root = ws.resolve()
        files = []
        for p in sorted(ws.rglob("*")):
            if not p.is_file() or p.is_symlink():
                continue
            try:
                rel = p.resolve().relative_to(root)
            except ValueError:
                continue  # lien ou chemin qui sort du dossier projet : ignoré
            if len(rel.parts) > 4:
                continue
            ext = p.suffix.lower()
            kind = ("image" if ext in self.IMAGE_EXTS
                    else "site" if ext in (".html", ".htm")
                    else "texte" if ext in self.TEXT_EXTS else "fichier")
            st = p.stat()
            files.append({"name": p.name, "path": rel.as_posix(), "kind": kind,
                          "bytes": st.st_size, "modified": st.st_mtime})
            if len(files) >= 300:
                break
        files.sort(key=lambda f: (f["path"] != "resume.md", f["kind"] != "image", f["path"]))
        return files

    def project_detail(self, pid, sign=None):
        """Détail complet pour la vue globale : plan, résultats, résumé, fichiers."""
        project = self.get(pid)
        if not project:
            ws = self._workspace(pid)
            if not ws or not ws.is_dir():
                return None
            project = self._orphan(ws)
        detail = dict(project)
        detail["progress"] = self._progress(project.get("tasks"))
        detail["files"] = self.project_files(project["id"])
        detail["html_previews"] = self.html_previews(project, sign=sign)
        resume = self._workspace(project["id"]) / "resume.md"
        detail["resume"] = (resume.read_text(encoding="utf-8", errors="replace")[:50000]
                            if resume.is_file() else "")
        return detail

    def html_previews(self, project, sign=None):
        """Sites à montrer dans l'aperçu vivant du détail du projet.

        D'abord les fichiers .html de l'espace projet, puis les pages HTML
        complètes trouvées dans les réponses des IA (projets terminés avant
        l'enregistrement automatique des sites). Sans doublon de contenu.
        Le HTML voyage comme donnée : l'interface l'affiche dans une iframe
        sandboxée, jamais dans son propre contexte. Avec `sign`, chaque site
        reçoit aussi une adresse signée /sandbox/milo/… servie par server.py
        avec sa propre CSP autorisant les scripts inline du site : un srcdoc
        hériterait de la CSP stricte de la page Milo (script-src 'self') et
        le bouton +1 du compteur ne ferait rien.
        """
        out, seen = [], set()
        ws = self._workspace(project["id"])
        if ws and ws.is_dir():
            for f in self.project_files(project["id"]):
                if f["kind"] != "site" or len(out) >= 10:
                    continue
                try:
                    content = (ws / f["path"]).read_text(
                        encoding="utf-8", errors="replace")[:200000]
                except OSError:
                    continue
                key = hashlib.sha256(content.encode("utf-8")).hexdigest()
                if content.strip() and key not in seen:
                    seen.add(key)
                    out.append({"name": f["path"], "source": "fichier du projet",
                                "content": content})
        for t in project.get("tasks") or []:
            for doc in extract_html_documents(t.get("result") or ""):
                if len(out) >= 10:
                    break
                key = hashlib.sha256(doc.encode("utf-8")).hexdigest()
                if key not in seen:
                    seen.add(key)
                    out.append({"name": "index.html" if not out else f"site-{len(out) + 1}.html",
                                "source": f"réponse de {t.get('provider') or 'l’IA'}",
                                "content": doc[:200000]})
        if sign:
            for i, site in enumerate(out):
                what = "milo:%s:%d" % (project["id"], i)
                site["url"] = "/sandbox/milo/%s/%d?s=%s" % (project["id"], i, sign(what))
        return out

    def project_file(self, pid, relpath, sign=None):
        """Aperçu en lecture seule d'un fichier du projet, chemin strictement protégé.

        Renvoie {name, path, kind, bytes, content} pour le texte,
        {…, data_url} pour une image, ou les seules métadonnées sinon.
        Lève ValueError si le chemin tente de sortir du dossier du projet.
        """
        ws = self._workspace(pid)
        if not ws:
            raise ValueError("Projet Milo introuvable.")
        rel = str(relpath or "").replace("\\", "/").strip("/")
        if not rel or ".." in rel.split("/"):
            raise ValueError("Chemin de fichier refusé.")
        root = ws.resolve()
        target = (root / rel).resolve()
        if root not in target.parents or not target.is_file():
            raise ValueError("Fichier introuvable dans ce projet.")
        ext = target.suffix.lower()
        size = target.stat().st_size
        out = {"name": target.name, "path": target.relative_to(root).as_posix(),
               "bytes": size, "kind": "fichier"}
        if ext in self.IMAGE_EXTS:
            out["kind"] = "image"
            if size <= 8 * 1024 * 1024:
                mime = mimetypes.guess_type(target.name)[0] or "image/png"
                out["data_url"] = (f"data:{mime};base64,"
                                   + base64.b64encode(target.read_bytes()).decode("ascii"))
            else:
                out["note"] = "Image trop lourde pour l'aperçu intégré."
        elif ext in self.TEXT_EXTS:
            out["kind"] = "texte"
            out["content"] = target.read_text(encoding="utf-8", errors="replace")[:200000]
            if sign and ext in (".html", ".htm"):
                what = "milofile:%s:%s" % (pid, out["path"])
                out["preview_url"] = "/sandbox/milo-file/%s/%s?s=%s" % (pid, out["path"], sign(what))
        else:
            out["note"] = "Aperçu non disponible pour ce type de fichier."
        return out

    def create(self, idea, source="local", approve_expensive=False):
        plan = self.plan(idea)
        project = {"id": uuid.uuid4().hex[:12], "created": time.time(), "source": source,
                   "status": "planifié", "spent_usd": 0.0, "spent_by_provider": {},
                   "approve_expensive": bool(approve_expensive), **plan}
        with self._lock:
            self._save(project)
        return project

    # ------------------------------------------------------------------ exécution
    def _verify(self, task, text):
        """Contrôle local du résultat (sans token) : (ok, motif)."""
        body = (text or "").strip()
        if len(body) < 40:
            return False, "réponse trop courte"
        low = body.lower()
        if any(s in low[:200] for s in ("je ne peux pas", "je suis désolé", "en tant qu'ia",
                                         "i cannot", "i'm sorry")):
            return False, "refus ou réponse évasive"
        return True, ""

    def _brief(self, project, task):
        """Brief court envoyé à l'IA externe : jamais tout l'historique."""
        done = [f"- {t['title']} : {t['result'][:400]}" for t in project["tasks"]
                if t["id"] in task["depends_on"] and t.get("result")]
        ctx = ("\nRésultats des étapes précédentes (extraits) :\n" + "\n".join(done)) if done else ""
        return (f"Projet : {project['idea'][:500]}\nTâche ({TASK_TYPES[task['type']]}) : {task['brief']}"
                f"{ctx}\nRéponds en français, de façon complète mais sans bavardage.")

    def _run_task(self, project, task, complete):
        """Exécute une tâche avec escalade de niveau si le résultat est insuffisant.

        En mode gratuit : seuls le local, Gemini Helium et Qwen gratuit sont
        appelés (jamais Claude/GPT, budget 0) ; si un agent gratuit échoue
        (quota épuisé, clé absente), repli propre sur le suivant, le local en
        dernier, avec un message clair sur la tâche.
        """
        free = self.free_mode()
        prices = self._prices()
        budget = 0.0 if free else float(self.settings.get("milo_budget_project_usd", 5.0) or 0)
        per_provider = {} if free else (self.settings.get("milo_budget_provider_usd") or {})
        threshold = 0.0 if free else float(self.settings.get("milo_approval_threshold_usd", 1.0) or 0)
        avail = {}
        for ref in self.brain.available():
            pid, model = ref.split(":", 1)
            avail.setdefault(pid, []).append(model)
        if free:
            avail = {pid: free_models(pid, ms) for pid, ms in avail.items()}
            order = FREE_ROUTING.get(task["type"], FREE_ROUTING["general"])
            providers = ([task["provider"]] if task["provider"] in FREE_PROVIDERS else []) + \
                [pid for pid in order if pid != task["provider"]]
            if "ollama" in providers:  # le local, illimité, toujours en dernier repli
                providers.remove("ollama")
                providers.append("ollama")
        else:
            providers = [task["provider"]]
        base_tier = task["tier"] or DIFFICULTY_TIER[task["difficulty"]]
        fallbacks = []
        for provider in providers:
            task["provider"] = provider
            tier = base_tier
            avoid = list(self.learning()["avoid"].get(f"{task['type']}|{provider}", ()))
            while True:
                chosen = choose_model(provider, avail.get(provider, []),
                                      task["difficulty"], prices, min_tier=tier, avoid=avoid)
                if not chosen:
                    if free and provider != providers[-1]:
                        fallbacks.append(f"{provider} indisponible")
                        break
                    task["status"] = "bloquée"
                    task["error"] = (f"Aucun modèle gratuit {provider} disponible."
                                     if free else f"Aucun modèle {provider} disponible.")
                    if fallbacks:
                        task["error"] += " Replis essayés : " + ", ".join(fallbacks) + "."
                    return
                model, tier, estimate = chosen
                if free:
                    estimate = 0.0
                task["model"], task["tier"] = model, tier
                spent_p = project["spent_by_provider"].get(provider, 0.0)
                cap_p = float(per_provider.get(provider, 0) or 0)
                if budget and project["spent_usd"] + estimate > budget:
                    task["status"] = "arrêtée (budget projet)"
                    task["error"] = f"Plafond projet atteint ({budget:.2f} $)."
                    return
                if cap_p and spent_p + estimate > cap_p:
                    task["status"] = "arrêtée (budget fournisseur)"
                    task["error"] = f"Plafond {provider} atteint ({cap_p:.2f} $)."
                    return
                if threshold and estimate > threshold and not project.get("approve_expensive"):
                    task["status"] = "en attente de validation"
                    task["error"] = (f"Étape estimée à {estimate:.2f} $ (> seuil {threshold:.2f} $) : "
                                     "validez-la dans le panneau Projet Milo pour continuer.")
                    return
                task["status"] = "en cours"
                self._save(project)
                started = time.time()
                try:
                    out = complete(f"{provider}:{model}",
                                   "Tu es un spécialiste qui réalise une tâche précise d'un projet.",
                                   [{"role": "user", "content": self._brief(project, task)}],
                                   max_tokens=DIFFICULTY_TOKENS[task["difficulty"]][1] * 2)
                    text, usage = out if isinstance(out, tuple) else (out, None)
                except Exception as e:
                    task["attempts"].append({"model": model, "tier": tier, "ok": False,
                                             "error": str(e)[:300], "seconds": round(time.time() - started, 1)})
                    self._journal({"kind": "attempt", "project": project["id"], "task": task["id"],
                                   "type": task["type"], "difficulty": task["difficulty"],
                                   "provider": provider, "model": model, "tier": tier,
                                   "cost_usd": 0.0, "ok": False, "escalated": tier < 3})
                    if free:
                        fallbacks.append(f"{provider} en échec ({str(e)[:120]})")
                        break  # repli sur l'agent gratuit suivant, jamais un payant
                    if tier < 3:
                        tier += 1
                        continue
                    task["status"] = "échec"
                    task["error"] = str(e)[:300]
                    return
                if free:
                    cost = 0.0
                elif usage and usage.get("input_tokens") is not None:
                    _, pin, pout = model_tier_price(provider, model, prices)
                    cost = (usage["input_tokens"] * pin + usage.get("output_tokens", 0) * pout) / 1_000_000
                else:
                    cost = estimate
                task["attempts"].append({"model": model, "tier": tier, "ok": True,
                                         "cost_usd": round(cost, 6),
                                         "seconds": round(time.time() - started, 1)})
                task["cost_usd"] = round(task.get("cost_usd", 0.0) + cost, 6)
                project["spent_usd"] = round(project["spent_usd"] + cost, 6)
                project["spent_by_provider"][provider] = round(spent_p + cost, 6)
                ok, why = self._verify(task, text)
                self._journal({"kind": "attempt", "project": project["id"], "task": task["id"],
                               "type": task["type"], "difficulty": task["difficulty"],
                               "provider": provider, "model": model, "tier": tier,
                               "cost_usd": round(cost, 6), "ok": ok,
                               "escalated": not ok and tier < 3})
                if ok:
                    task["result"] = text
                    task["status"] = "terminée"
                    if fallbacks:
                        task["error"] = ("Repli gratuit : " + ", ".join(fallbacks) +
                                         f" ; tâche faite par {provider} ({model}), coût 0.")
                    return
                task["attempts"][-1]["ok"] = False
                task["attempts"][-1]["error"] = f"contrôle local : {why} — escalade niveau {tier + 1}"
                if free:
                    avoid.append(model)  # autre modèle gratuit, sinon agent suivant
                    if choose_model(provider, avail.get(provider, []), task["difficulty"],
                                    prices, min_tier=tier, avoid=avoid):
                        continue
                    if provider == providers[-1]:
                        task["result"] = text
                        task["status"] = "terminée (à relire)"
                        task["error"] = f"Résultat gardé malgré le contrôle local : {why}."
                        if fallbacks:
                            task["error"] += " Replis gratuits : " + ", ".join(fallbacks) + "."
                        return
                    fallbacks.append(f"{provider} insuffisant ({why})")
                    break
                if tier >= 3:
                    task["result"] = text
                    task["status"] = "terminée (à relire)"
                    task["error"] = f"Résultat gardé malgré le contrôle local : {why}."
                    return
                tier += 1  # on réessaie un niveau au-dessus, seulement si insuffisant
        task["status"] = "échec"
        task["error"] = ("Mode gratuit : aucun agent gratuit n'a pu faire la tâche ("
                         + ", ".join(fallbacks) + "). Aucun modèle payant appelé.")

    def run(self, pid, complete=None, approve_expensive=None):
        """Exécute/reprend un projet. Les tâches terminées ne sont pas refaites."""
        with self._lock:
            if pid in self._running:
                return self.get(pid)
            project = self.get(pid)
            if not project:
                raise ValueError("Projet Milo introuvable.")
            if approve_expensive is not None:
                project["approve_expensive"] = bool(approve_expensive)
            self._running.add(pid)
        complete = complete or (lambda ref, system, messages, max_tokens=4096:
                                self.brain.complete(ref, system, messages, max_tokens, 0.4))
        try:
            project["status"] = "en cours"
            self._save(project)
            parallel = max(1, int(self.settings.get("milo_parallel", 2) or 1))
            while True:
                done = {t["id"] for t in project["tasks"] if t["status"].startswith("terminée")}
                ready = [t for t in project["tasks"]
                         if t["status"] in ("à faire", "en attente de validation", "échec")
                         and all(d in done for d in t["depends_on"]) and t["provider"]]
                if not ready:
                    break
                if parallel > 1 and len(ready) > 1:
                    with ThreadPoolExecutor(max_workers=parallel) as pool:
                        list(pool.map(lambda t: self._run_task(project, t, complete), ready))
                else:
                    for t in ready:
                        self._run_task(project, t, complete)
                        self._save(project)
                self._save(project)
                if any(t["status"].startswith(("arrêtée", "en attente")) for t in ready):
                    break
            statuses = [t["status"] for t in project["tasks"]]
            if all(s.startswith("terminée") for s in statuses):
                project["status"] = "terminé"
            elif any(s == "en attente de validation" for s in statuses):
                project["status"] = "en attente de validation"
            elif any(s.startswith("arrêtée") for s in statuses):
                project["status"] = "arrêté (budget)"
            elif any(s in ("échec", "bloquée") for s in statuses):
                project["status"] = "partiel"
            else:
                project["status"] = "en pause"
            self._save(project)
            return project
        finally:
            with self._lock:
                self._running.discard(pid)

    def run_async(self, pid, approve_expensive=None):
        threading.Thread(target=lambda: self.run(pid, approve_expensive=approve_expensive),
                         daemon=True).start()
        return self.get(pid)

    # ------------------------------------------------------------------ accès distant
    def remote_token(self, create=False):
        """Jeton d'accès distant, stocké dans le coffre de clés (DPAPI sous Windows)."""
        token = self.keys.get("milo_remote_token")
        if not token and create:
            token = secrets.token_urlsafe(32)
            self.keys.set("milo_remote_token", token)
        return token

    def regenerate_remote_token(self):
        """Nouveau jeton d'accès distant : l'ancien cesse aussitôt de fonctionner.
        La valeur n'est renvoyée qu'à l'appelant, une seule fois, jamais journalisée."""
        token = secrets.token_urlsafe(32)
        self.keys.set("milo_remote_token", token)
        return token

    def check_remote_token(self, presented):
        token = self.remote_token()
        return bool(token) and bool(presented) and secrets.compare_digest(presented, token)

    def submit_order(self, idea, approve_expensive=False):
        """Ordre reçu de Muse (téléphone) : crée le projet et le lance."""
        project = self.create(idea, source="distant", approve_expensive=approve_expensive)
        self.run_async(project["id"])
        return {"order_id": project["id"], "status": project["status"],
                "estimate_usd": project["estimate_usd"],
                "tasks": [{"title": t["title"], "provider": t["provider"],
                           "model": t["model"]} for t in project["tasks"]]}

    def order_status(self, oid):
        p = self.get(oid)
        if not p:
            return None
        return {"order_id": p["id"], "status": p["status"], "idea": p["idea"],
                "estimate_usd": p["estimate_usd"], "spent_usd": p.get("spent_usd", 0),
                "tasks": [{"title": t["title"], "status": t["status"],
                           "provider": t["provider"], "model": t["model"],
                           "result": t.get("result", "")[:4000]} for t in p["tasks"]]}


def make_remote_handler(milo: Milo):
    """API distante minimale, authentifiée par jeton Bearer.

    Routes : GET /milo/health · POST /milo/orders {idea, approve_expensive?}
             GET /milo/orders/<id>
    À n'exposer que sur un réseau privé (Tailscale) : voir README.
    """
    class Handler(BaseHTTPRequestHandler):
        server_version = "Milo"

        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _auth(self):
            presented = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
            return milo.check_remote_token(presented)

        def _dispatch(self, method):
            path = urlparse(self.path).path
            if path == "/milo/health" and method == "GET":
                return self._json({"app": "milo", "ok": True})
            if not self._auth():
                return self._json({"error": "Jeton d'accès distant invalide ou absent."}, 401)
            try:
                if path == "/milo/orders" and method == "POST":
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > 100_000:
                        return self._json({"error": "Ordre trop volumineux."}, 413)
                    body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                    return self._json(milo.submit_order(str(body.get("idea") or ""),
                                                        bool(body.get("approve_expensive"))), 201)
                m = re.match(r"^/milo/orders/([\w-]+)$", path)
                if m and method == "GET":
                    status = milo.order_status(m.group(1))
                    return self._json(status or {"error": "Ordre introuvable."},
                                      200 if status else 404)
                return self._json({"error": "Route inconnue."}, 404)
            except (ValueError, json.JSONDecodeError) as e:
                return self._json({"error": str(e)}, 400)
            except Exception as e:  # ne jamais fuiter de détail interne
                return self._json({"error": f"Erreur interne : {type(e).__name__}"}, 500)

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

    return Handler


def serve_remote(milo: Milo, bind: str, port: int):
    """Démarre le serveur distant. Refuse les adresses publiques par défaut."""
    if bind in ("0.0.0.0", "::", "") and not milo.settings.get("milo_remote_allow_public"):
        raise ValueError("Accès distant refusé sur une adresse publique : liez Milo à "
                         "127.0.0.1 ou à l'adresse Tailscale du PC (milo_remote_bind).")
    httpd = ThreadingHTTPServer((bind, int(port)), make_remote_handler(milo))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd
