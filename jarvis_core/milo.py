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
import html as _html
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


# ------------------------------------------------- fiches points forts / faiblesses
# Vision de Maxence : Milo connaît chaque IA — comment elle fonctionne, ses
# points forts, ses points faibles — puis, quand un projet arrive, il divise
# les tâches pour que chaque IA fasse son point fort, et il rassemble tout.
# Jamais la même tâche envoyée à toutes les IA.
# Chaque fiche note l'IA de 0 à 10 par type de tâche. Les fiches sont visibles
# et modifiables dans Milo (onglet Modèles, « Points forts des IA ») ; les
# modifications vivent dans le réglage milo_strengths et priment sur ces défauts.
PROVIDER_LABELS = {
    "anthropic": "Claude", "openai": "ChatGPT", "gemini": "Gemini",
    "qwen": "Qwen", "ollama": "Local (Ollama)",
}
DEFAULT_STRENGTHS = {
    "anthropic": {
        "resume": "Le plus réfléchi : architecture, revue et problèmes difficiles. "
                  "Il lit de longs contextes et explique ses choix.",
        "forces": ["Architecture et cadrage de projet", "Revue de code et problèmes difficiles",
                   "Raisonnement long et prudent", "Rédaction soignée"],
        "faiblesses": ["Le plus cher des agents", "Pas de génération d'images",
                       "Plus lent sur les gros modèles"],
        "vitesse": "moyenne", "vitesse_score": 3,
        "cout": "élevé (abonnement Claude ≠ crédits API, facturés à part)",
        "limites": "Crédits API requis ; en pause en mode gratuit.",
        "niveaux": {"1": "Haiku : rapide et pas cher, petites tâches",
                    "2": "Sonnet : l'équilibre, la plupart des tâches",
                    "3": "Opus : le plus fort, architecture et cas difficiles"},
        "scores": {"architecture": 10, "code": 9.5, "design": 7, "image": 2,
                   "longdoc": 9, "review": 10, "writing": 9, "research": 8, "general": 8.5},
    },
    "openai": {
        "resume": "Le plus polyvalent côté création : graphismes, design d'interface "
                  "et rédaction fluide.",
        "forces": ["Graphismes et design d'interface", "Rédaction et idées créatives",
                   "Bon code généraliste", "Images (modèles compatibles)"],
        "faiblesses": ["Moins rigoureux que Claude en revue longue",
                       "Coût vite élevé sur les gros modèles"],
        "vitesse": "rapide", "vitesse_score": 4,
        "cout": "moyen à élevé selon le niveau",
        "limites": "Crédits API requis ; en pause en mode gratuit.",
        "niveaux": {"1": "nano/mini : rapide et pas cher, petites tâches",
                    "2": "modèle standard : design, rédaction, code courant",
                    "3": "gros modèle : tâches complexes et créatives"},
        "scores": {"architecture": 8.5, "code": 8.5, "design": 9.5, "image": 8.5,
                   "longdoc": 7.5, "review": 8.5, "writing": 9, "research": 8.5, "general": 8},
    },
    "gemini": {
        "resume": "Le champion des images et des très longs documents ; "
                  "Helium est gratuit et marche déjà chez Maxence.",
        "forces": ["Images et visuels", "Très longs documents et analyse",
                   "Recherche et synthèse", "Palier gratuit (Helium)"],
        "faiblesses": ["Code moins régulier que Qwen ou Claude",
                       "Réponses parfois trop longues"],
        "vitesse": "rapide", "vitesse_score": 4,
        "cout": "gratuit pour Helium (limites de quota), payant au-delà",
        "limites": "Quota gratuit limité ; seuls les modèles Helium sont utilisés en mode gratuit.",
        "niveaux": {"1": "Helium / Flash-Lite : gratuit ou presque, rapide",
                    "2": "Flash : équilibre vitesse / qualité",
                    "3": "Pro : longs documents et analyse poussée"},
        "scores": {"architecture": 7.5, "code": 7.5, "design": 8.5, "image": 9.5,
                   "longdoc": 9.5, "review": 7, "writing": 8, "research": 9, "general": 7.5},
    },
    "qwen": {
        "resume": "Le codeur en volume : beaucoup de code, vite et pas cher, "
                  "avec un quota gratuit de départ.",
        "forces": ["Code en volume, rapide", "Très bon rapport qualité / prix",
                   "Quota gratuit de départ (flash/turbo)", "Bon en tâches générales"],
        "faiblesses": ["Architecture et revue moins profondes que Claude",
                       "Images et design en retrait"],
        "vitesse": "rapide", "vitesse_score": 4,
        "cout": "faible ; gratuit dans le quota de départ",
        "limites": "Clé Model Studio en région Singapour ; quota gratuit limité dans le temps.",
        "niveaux": {"1": "qwen-flash / qwen-turbo : gratuit dans le quota, code courant",
                    "2": "qwen-plus / qwen3-coder : code plus exigeant",
                    "3": "qwen-max : le plus fort de la famille"},
        "scores": {"architecture": 7, "code": 9, "design": 6, "image": 5,
                   "longdoc": 7.5, "review": 7, "writing": 7, "research": 7, "general": 7.5},
    },
    "ollama": {
        "resume": "Le modèle de Maxence, sur son PC : illimité, privé, sans token. "
                  "Il planifie, cadre et relit ; les grosses tâches partent chez les spécialistes.",
        "forces": ["Illimité et gratuit, rien ne sort du PC", "Planification et cadrage local",
                   "Revue et petites tâches", "Disponible hors ligne"],
        "faiblesses": ["Petit modèle (4B) : moins fort que les grosses IA",
                       "Pas d'images", "Vitesse selon le PC"],
        "vitesse": "selon le PC", "vitesse_score": 3,
        "cout": "0 (tourne sur le PC)",
        "limites": "Qualité limitée par la taille du modèle local ; pas d'accès internet propre.",
        "niveaux": {"1": "petit modèle local (ex. qwen3.5:4b) : planification, revue, petites tâches",
                    "2": "modèle local moyen si installé",
                    "3": "gros modèle local si le PC le permet"},
        "scores": {"architecture": 5, "code": 5, "design": 3, "image": 1,
                   "longdoc": 4.5, "review": 5, "writing": 5.5, "research": 4, "general": 6},
    },
}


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

    # -------------------------------------------------- fiches points forts
    def strengths(self):
        """Fiches points forts/faiblesses par IA, modifications de Maxence incluses.

        Le réglage milo_strengths peut surcharger les notes (scores 0-10 par
        type de tâche) et les textes de chaque fiche. Tout est borné et
        nettoyé ici : une fiche abîmée ne casse jamais la répartition.
        """
        import copy as _copy
        fiches = _copy.deepcopy(DEFAULT_STRENGTHS)
        for pid, over in (self.settings.get("milo_strengths") or {}).items():
            if pid not in fiches or not isinstance(over, dict):
                continue
            for key in ("resume", "vitesse", "cout", "limites"):
                if isinstance(over.get(key), str) and over[key].strip():
                    fiches[pid][key] = over[key].strip()[:600]
            for key in ("forces", "faiblesses"):
                if isinstance(over.get(key), list) and over[key]:
                    fiches[pid][key] = [str(x)[:200] for x in over[key] if str(x).strip()][:8]
            for type_, score in (over.get("scores") or {}).items():
                if type_ in TASK_TYPES:
                    try:
                        fiches[pid]["scores"][type_] = max(0.0, min(10.0, float(score)))
                    except (TypeError, ValueError):
                        pass
        for pid, fiche in fiches.items():
            fiche["provider"] = pid
            fiche["label"] = PROVIDER_LABELS.get(pid, pid)
        return fiches

    def strengths_view(self):
        """Fiches + apprentissage local, pour l'écran « Points forts des IA »."""
        learned = self.learning()
        fiches = self.strengths()
        for pid, fiche in fiches.items():
            fiche["learned"] = {
                type_: learned["adjustments"].get(f"{type_}|{pid}")
                for type_ in TASK_TYPES
                if learned["adjustments"].get(f"{type_}|{pid}")}
        return {"free_mode": self.free_mode(),
                "types": TASK_TYPES,
                "fiches": [fiches[pid] for pid in
                           ("anthropic", "openai", "gemini", "qwen", "ollama") if pid in fiches],
                "learning_notes": learned["notes"]}

    def reset_learning(self):
        """Réinitialise l'apprentissage local (réversible : journal archivé, pas effacé)."""
        with self._lock:
            if self.journal_path.is_file():
                archive = self.dir / f"journal-archive-{int(time.time())}.jsonl"
                self.journal_path.replace(archive)
                return {"reset": True, "archive": archive.name}
            return {"reset": True, "archive": ""}

    def _rank_providers(self, task_type, difficulty, avail, prices, learned, min_tier=None):
        """Classe les IA disponibles pour un type de tâche, de la meilleure à la moins bonne.

        Score = point fort de la fiche (note /10 × 10) + petite prime de
        vitesse − pénalité de coût + ajustement appris de l'historique.
        En mode gratuit : seules les IA gratuites concourent, le local reçoit
        une prime (illimité, privé) qui le met devant pour le cadrage et la
        revue, mais Qwen garde le code et Gemini les images/longs documents.
        Une répartition manuelle milo_routing, si Maxence en a mis une pour ce
        type, restreint le concours à sa liste (dans son ordre en cas d'égalité).
        """
        fiches = self.strengths()
        free = self.free_mode()
        custom = []
        if not free:
            prefs = (self.settings.get("milo_routing") or {}).get(task_type)
            if isinstance(prefs, list) and prefs:
                custom = [str(p) for p in prefs]
        pool = custom or (list(FREE_PROVIDERS) if free else list(fiches))
        order_hint = {pid: i for i, pid in enumerate(
            (FREE_ROUTING if free else DEFAULT_ROUTING).get(task_type, []))}
        ranked = []
        for pid in pool:
            models = avail.get(pid, [])
            if free:
                models = free_models(pid, models)
            if not models or pid not in fiches:
                continue
            chosen = choose_model(pid, models, difficulty, prices, min_tier=min_tier,
                                  avoid=learned["avoid"].get(f"{task_type}|{pid}", ()))
            if not chosen:
                continue
            model, tier, estimate = chosen
            strength = float(fiches[pid]["scores"].get(task_type, 5))
            adj = float((learned["adjustments"].get(f"{task_type}|{pid}") or {})
                        .get("adjustment", 0))
            score = strength * 10 + float(fiches[pid].get("vitesse_score", 3)) * 0.5 + adj
            if free:
                estimate = 0.0
                if pid == "ollama":
                    score += 25  # illimité et privé : cadrage/revue en local d'abord
            else:
                score -= min(30.0, estimate * 400)  # le coût compte, sans écraser le point fort
            score -= order_hint.get(pid, 9) * 0.01  # départage seulement
            if custom:
                score -= custom.index(pid) * 0.01
            ranked.append({"provider": pid, "label": fiches[pid]["label"], "model": model,
                           "tier": tier, "estimate_usd": estimate, "strength": strength,
                           "adjustment": adj, "score": round(score, 2)})
        return sorted(ranked, key=lambda c: -c["score"])

    def _why(self, task_type, cand):
        """Une phrase simple : pourquoi cette tâche va à cette IA."""
        label, strength = cand["label"], cand["strength"]
        head = f"{TASK_TYPES.get(task_type, task_type)} → {label} : "
        if cand["provider"] == "ollama" and strength < 7.5:
            # Le local n'est pas le plus fort, mais il est illimité et privé :
            # cadrage et revue chez lui d'abord, spécialistes en repli.
            why = head + "en local d'abord (illimité, privé, coût 0)"
        elif strength >= 7.5:
            why = head + f"son point fort ({strength:g}/10)"
            if self.free_mode() and cand["provider"] != "ollama":
                why += ", et gratuit"
            elif cand["provider"] == "ollama":
                why += ", local et illimité, coût 0"
        else:
            why = head + f"le meilleur choix disponible ({strength:g}/10)"
            if self.free_mode() and cand["provider"] != "ollama":
                why += ", et gratuit"
        if not self.free_mode() and cand["provider"] != "ollama" \
                and cand["estimate_usd"] <= 0.01:
            why += ", bon rapport qualité/prix"
        if cand["adjustment"] >= 5:
            why += ", favorisé par l'historique"
        elif cand["adjustment"] <= -5:
            why += ", malgré des échecs passés (aucune meilleure IA disponible)"
        return why + "."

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
        """Statistiques et ajustements déduits de l'historique (transparents).

        Deux niveaux, tous deux locaux et réversibles (bouton de réinitialisation
        dans « Points forts des IA », journal archivé) :
        - par modèle : un modèle qui échoue souvent sur un type de tâche est évité ;
        - par IA et type de tâche : les réussites (essais réussis, retours « Bien »)
          favorisent l'IA pour ce type, les échecs (« Pas bien » compris) la font
          reculer dans la répartition, sans jamais l'interdire complètement.
        """
        stats, escalations, by_provider = {}, {}, {}
        for e in self.journal():
            if e.get("kind") == "attempt":
                key = (e.get("type"), e.get("provider"), e.get("model"))
                st = stats.setdefault(key, {"attempts": 0, "failures": 0, "cost_usd": 0.0})
                st["attempts"] += 1
                st["failures"] += 0 if e.get("ok") else 1
                st["cost_usd"] = round(st["cost_usd"] + float(e.get("cost_usd") or 0), 6)
                bp = by_provider.setdefault((e.get("type"), e.get("provider")),
                                            {"successes": 0, "failures": 0})
                bp["successes" if e.get("ok") else "failures"] += 1
                if e.get("escalated"):
                    k2 = (e.get("type"), e.get("difficulty"))
                    escalations[k2] = escalations.get(k2, 0) + 1
            elif e.get("kind") == "feedback" and e.get("rating") in ("bien", "pas bien"):
                bp = by_provider.setdefault((e.get("type"), e.get("provider")),
                                            {"successes": 0, "failures": 0})
                bp["successes" if e.get("rating") == "bien" else "failures"] += 1
                if e.get("rating") == "pas bien":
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
        adjustments = {}
        for (type_, provider), bp in sorted(by_provider.items()):
            if type_ not in TASK_TYPES or provider not in PROVIDER_LABELS:
                continue
            n = bp["successes"] + bp["failures"]
            if n < 2:
                continue
            rate = bp["successes"] / n
            # ±18 au plus, en douceur : il faut plusieurs résultats pour déplacer
            # la répartition, et un retournement reste toujours possible.
            adj = round(max(-18.0, min(18.0, (rate - 0.5) * 40 * min(1.0, n / 4))), 1)
            if not adj:
                continue
            adjustments[f"{type_}|{provider}"] = {
                "successes": bp["successes"], "failures": bp["failures"],
                "adjustment": adj}
            if abs(adj) >= 5:
                verb = "favorisé" if adj > 0 else "évité"
                notes.append(f"{PROVIDER_LABELS[provider]} {verb} pour « {TASK_TYPES[type_]} » : "
                             f"{bp['successes']} réussite(s), {bp['failures']} échec(s) "
                             f"dans l'historique (ajustement {adj:+g}).")
        return {"stats": [{"type": k[0], "provider": k[1], "model": k[2], **v}
                          for k, v in sorted(stats.items())],
                "avoid": {f"{k[0]}|{k[1]}": v for k, v in avoid.items()},
                "tier_bonus": {f"{k[0]}|{k[1]}": v for k, v in tier_bonus.items()},
                "adjustments": adjustments,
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
        prices = self._prices()
        learned = self.learning()
        total = 0.0
        for t in tasks:
            t["difficulty"] = assess_difficulty(t["brief"] + " " + idea, t["type"])
            t["status"] = "à faire"
            t["attempts"] = []
            t["result"] = ""
            t["cost_usd"] = 0.0
            bonus = learned["tier_bonus"].get(f"{t['type']}|{t['difficulty']}", 0)
            # Répartition selon les points forts : chaque tâche va à l'IA dont
            # c'est le point fort (fiche), coût, mode gratuit, clés disponibles
            # et historique compris. Jamais la même tâche à toutes les IA.
            ranked = self._rank_providers(
                t["type"], t["difficulty"], avail, prices, learned,
                min_tier=min(3, DIFFICULTY_TIER[t["difficulty"]] + bonus))
            t["candidates"] = ranked[:3]
            if ranked:
                best = ranked[0]
                t["provider"], t["model"], t["tier"] = best["provider"], best["model"], best["tier"]
                t["estimate_usd"] = 0.0 if self.free_mode() else best["estimate_usd"]
                t["why"] = self._why(t["type"], best)
            else:
                t["provider"], t["model"], t["tier"], t["estimate_usd"] = "", "", 0, 0.0
                t["why"] = ""
                t["status"] = "bloquée"
                t["error"] = "Aucune IA disponible pour cette tâche (clé manquante ou Ollama arrêté)."
            total += t.get("estimate_usd", 0.0)
        return {"idea": idea, "planner": planner, "tasks": tasks,
                "distribution": [t["why"] for t in tasks if t.get("why")],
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
        final = project.get("final") or {}
        if final.get("message"):
            lines += [f"**Résultat final : {final['message']}**", ""]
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

    # ------------------------------------------------------------------ assemblage final
    # Vision de Maxence : Milo est le chef. Il envoie le travail aux autres IA,
    # récupère tout ce qu'elles produisent (code, images, textes), rassemble
    # tout dans Milo et fabrique UN résultat final unique, montré à droite de
    # l'écran. Maxence n'a pas à aller chercher les morceaux dans chaque IA :
    # ils restent consultables dans le détail, mais le panneau de droite
    # affiche par défaut le résultat final assemblé (dossier resultat/).
    # Assemblage local d'abord (règles, coût 0) ; un agent n'aide que si les
    # morceaux ne forment pas un site complet (fragment HTML) : modèle local,
    # puis, en mode gratuit seulement, Gemini Helium / Qwen gratuit. Jamais
    # Claude ni GPT pour assembler en mode gratuit.
    _HTML_PRIORITY = {"code": 50, "design": 40, "general": 30, "writing": 20,
                      "architecture": 10, "review": 5}
    _TEXT_INTO_SITE = ("writing", "research", "longdoc", "general")

    @staticmethod
    def _done_tasks(project):
        return [t for t in project.get("tasks") or []
                if str(t.get("status", "")).startswith("terminée") and (t.get("result") or "").strip()]

    @staticmethod
    def _piece_text(task):
        """Texte d'un morceau, sans ses pages HTML complètes ni ses blocs de code HTML."""
        text = _HTML_FENCE.sub("", task.get("result") or "")
        for doc in extract_html_documents(task.get("result") or ""):
            text = text.replace(doc, "")
        return text.strip()

    def _assembly_signature(self, project):
        h = hashlib.sha256()
        for t in self._done_tasks(project):
            h.update(t["id"].encode()); h.update((t.get("result") or "").encode("utf-8"))
        for f in self.project_files(project["id"]):
            if f["kind"] == "image" and not f["path"].startswith("resultat/"):
                h.update(f"{f['path']}:{f['bytes']}".encode())
        return h.hexdigest()

    def _html_candidates(self, project):
        out = []
        for t in self._done_tasks(project):
            for doc in extract_html_documents(t.get("result") or ""):
                score = self._HTML_PRIORITY.get(t["type"], 15) + min(len(doc), 20000) / 20000
                out.append((score, t, doc))
        return sorted(out, key=lambda c: -c[0])

    def _assembly_agent_html(self, project, fragments, complete):
        """Fragment(s) HTML sans page complète : un agent aide à assembler.
        Local d'abord ; en mode gratuit, Helium/Qwen gratuit ensuite (coût 0).
        Hors mode gratuit, local seulement : pas de dépense surprise."""
        if not complete or not fragments:
            return "", ""
        avail = {}
        for ref in self.brain.available():
            pid, model = ref.split(":", 1)
            avail.setdefault(pid, []).append(model)
        if self.free_mode():
            avail = {pid: free_models(pid, ms) for pid, ms in avail.items()}
            order = ["ollama", "gemini", "qwen"]
        else:
            order = ["ollama"]
        prompt = (f"Projet : {project['idea'][:500]}\nAssemble ces morceaux HTML en UNE page "
                  "HTML complète et fonctionnelle (<!doctype html>…</html>), CSS et JavaScript "
                  "intégrés, sans aucune ressource réseau. Réponds uniquement par le code HTML.\n\n"
                  + "\n\n".join(fragments)[:12000])
        for pid in order:
            for model in avail.get(pid, [])[:1]:
                try:
                    out = complete(f"{pid}:{model}",
                                   "Tu assembles des morceaux en un résultat final complet.",
                                   [{"role": "user", "content": prompt}], max_tokens=8000)
                    text = out[0] if isinstance(out, tuple) else out
                    docs = extract_html_documents(text or "")
                    if docs:
                        return docs[0], f"{pid}:{model}"
                except Exception:
                    continue
        return "", ""

    def _build_final(self, project, complete=None):
        """Fabrique le résultat final unique dans resultat/. Lève si impossible."""
        done = self._done_tasks(project)
        if not done:
            raise ValueError("aucune tâche terminée à assembler")
        ws = self._workspace(project["id"])
        out = ws / "resultat"
        out.mkdir(exist_ok=True)
        # Images du projet : copiées dans resultat/assets/ et incorporées en
        # data: dans la page finale (l'aperçu sandboxé n'a aucun accès réseau,
        # img-src data: seulement : un lien relatif ne s'afficherait pas).
        images = []
        for f in self.project_files(project["id"]):
            if f["kind"] != "image" or f["path"].startswith("resultat/"):
                continue
            data = (ws / f["path"]).read_bytes()
            assets = out / "assets"
            assets.mkdir(exist_ok=True)
            (assets / f["name"]).write_bytes(data)
            uri = ""
            if len(data) <= 8 * 1024 * 1024:
                mime = mimetypes.guess_type(f["name"])[0] or "image/png"
                uri = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
            images.append({"name": f["name"], "path": f"assets/{f['name']}", "uri": uri})
        candidates = self._html_candidates(project)
        assembled_by = "Milo, en local (règles, sans token)"
        missing = [t["title"] for t in project.get("tasks") or []
                   if not str(t.get("status", "")).startswith("terminée")]
        if not candidates:
            fragments = [m.strip() for t in done
                         for m in _HTML_FENCE.findall(t.get("result") or "")
                         if "</html" not in m.lower() and "<" in m]
            doc, who = self._assembly_agent_html(project, fragments, complete)
            if doc:
                candidates = [(1, done[0], doc)]
                assembled_by = f"Milo avec l'aide de {who} (coût 0)"
            elif fragments:
                body = "\n".join(fragments)
                doc = ("<!DOCTYPE html>\n<html lang=\"fr\"><head><meta charset=\"utf-8\">"
                       f"<title>{_html.escape(project['idea'][:80])}</title></head>"
                       f"<body>\n{body}\n</body></html>")
                candidates = [(1, done[0], doc)]
        if candidates:
            _, base_task, page = candidates[0]
            extras = []
            for t in done:
                if t["id"] == base_task["id"] or t["type"] not in self._TEXT_INTO_SITE:
                    continue
                text = self._piece_text(t)
                if len(text) >= 40:
                    paras = "".join(f"<p>{_html.escape(p.strip())}</p>"
                                    for p in re.split(r"\n\s*\n", text) if p.strip())
                    extras.append(f"<section><h2>{_html.escape(t['title'])}</h2>{paras}</section>")
            for img in images:
                if img["uri"]:
                    extras.append(f"<section><h2>{_html.escape(img['name'])}</h2>"
                                  f"<img src=\"{img['uri']}\" alt=\"{_html.escape(img['name'])}\" "
                                  "style=\"max-width:100%\"></section>")
            if extras:
                block = ("\n<!-- Assemblé par Milo : morceaux des autres IA intégrés au résultat final -->\n"
                         + "\n".join(extras) + "\n")
                page = (re.sub(r"</body\s*>", block + "</body>", page, count=1, flags=re.I)
                        if re.search(r"</body\s*>", page, re.I) else page + block)
            (out / "index.html").write_text(page, encoding="utf-8")
            kind, path = "site", "resultat/index.html"
        else:
            lines = [f"# {project['idea']}", "",
                     "Résultat final assemblé par Milo à partir des morceaux des IA.", ""]
            sections = []
            for t in done:
                lines += [f"## {t['title']}", "", (t.get("result") or "").strip(), ""]
                sections.append(
                    f"<section><h2>{_html.escape(t['title'])}</h2>"
                    f"<div style=\"white-space:pre-wrap\">{_html.escape((t.get('result') or '').strip())}</div></section>")
            for img in images:
                lines += [f"![{img['name']}]({img['path']})", ""]
                if img["uri"]:
                    sections.append(f"<section><h2>{_html.escape(img['name'])}</h2>"
                                    f"<img src=\"{img['uri']}\" alt=\"{_html.escape(img['name'])}\" "
                                    "style=\"max-width:100%\"></section>")
            (out / "resultat.md").write_text("\n".join(lines), encoding="utf-8")
            page = ("<!DOCTYPE html>\n<html lang=\"fr\"><head><meta charset=\"utf-8\">"
                    f"<title>{_html.escape(project['idea'][:80])}</title>"
                    "<style>body{font-family:system-ui,sans-serif;max-width:820px;margin:2rem auto;"
                    "padding:0 1rem;line-height:1.55}section{margin:2rem 0}</style></head><body>"
                    f"<h1>{_html.escape(project['idea'])}</h1>"
                    "<p><em>Résultat final assemblé par Milo.</em></p>"
                    + "\n".join(sections) + "</body></html>")
            (out / "index.html").write_text(page, encoding="utf-8")
            kind, path = "document", "resultat/resultat.md"
        sources = [t["id"] for t in done]
        (out / "LISEZ-MOI.md").write_text(
            f"# Résultat final — {project['idea']}\n\n"
            f"Assemblé par {assembled_by}, à partir de {len(done)} morceau(x) des IA "
            f"({', '.join(sources)}). Le fichier à ouvrir est `index.html`"
            + (" (document : `resultat.md`).\n" if kind == "document" else ".\n")
            + "Les morceaux d'origine restent dans le dossier du projet et dans le détail Milo.\n"
            + (f"\nAttention, projet incomplet : il manque {', '.join(missing)}.\n" if missing else ""),
            encoding="utf-8")
        status = "assemblé (partiel)" if missing else "assemblé"
        message = (f"Résultat final assemblé par Milo à partir de {len(done)} morceau(x) des IA : "
                   "il s'ouvre à droite de l'écran."
                   + (f" Attention, il manque : {', '.join(missing)}." if missing else ""))
        return {"status": status, "kind": kind, "path": path,
                "preview_path": "resultat/index.html", "message": message,
                "sources": sources, "assembled_by": assembled_by, "cost_usd": 0.0,
                "missing": missing, "assembled_at": time.time()}

    def _assemble(self, project, complete=None):
        """Étape d'assemblage après les tâches. Ne refait rien si les morceaux
        n'ont pas changé (reprise). Échec : repli clair sur le meilleur morceau,
        sans perdre les résultats des IA."""
        done = self._done_tasks(project)
        if not done:
            project["final"] = {"status": "échec", "kind": "", "path": "", "preview_path": "",
                                "message": "Assemblage impossible : aucune tâche terminée. "
                                           "Les résultats des IA, s'il y en a, restent dans le détail du projet.",
                                "sources": [], "assembled_by": "", "cost_usd": 0.0,
                                "missing": [t["title"] for t in project.get("tasks") or []],
                                "assembled_at": time.time(), "signature": ""}
            return project["final"]
        signature = self._assembly_signature(project)
        old = project.get("final") or {}
        ws = self._workspace(project["id"])
        if old.get("signature") == signature and old.get("preview_path") \
                and (ws / old["preview_path"]).is_file():
            return old
        try:
            final = self._build_final(project, complete)
        except Exception as e:
            # Repli : le meilleur morceau devient le résultat montré, avec un
            # message clair. Rien n'est perdu : les morceaux restent en place.
            out = ws / "resultat"
            out.mkdir(exist_ok=True)
            candidates = self._html_candidates(project)
            if candidates:
                (out / "index.html").write_text(candidates[0][2], encoding="utf-8")
                kind, path = "site", "resultat/index.html"
            else:
                best = max(done, key=lambda t: len(t.get("result") or ""))
                (out / "resultat.md").write_text(
                    f"# {project['idea']}\n\n{(best.get('result') or '').strip()}\n", encoding="utf-8")
                (out / "index.html").write_text(
                    "<!DOCTYPE html>\n<html lang=\"fr\"><head><meta charset=\"utf-8\">"
                    f"<title>{_html.escape(project['idea'][:80])}</title></head><body>"
                    f"<h1>{_html.escape(project['idea'])}</h1>"
                    f"<div style=\"white-space:pre-wrap\">{_html.escape((best.get('result') or '').strip())}</div>"
                    "</body></html>", encoding="utf-8")
                kind, path = "document", "resultat/resultat.md"
            final = {"status": "repli", "kind": kind, "path": path,
                     "preview_path": "resultat/index.html",
                     "message": "L'assemblage complet a échoué "
                                f"({str(e)[:160]}). Milo montre le meilleur morceau des IA à la place ; "
                                "tous les morceaux restent consultables dans le détail du projet.",
                     "sources": [t["id"] for t in done], "assembled_by": "Milo, en local (repli)",
                     "cost_usd": 0.0, "missing": [], "assembled_at": time.time()}
        final["signature"] = signature
        project["final"] = final
        self._journal({"kind": "assembly", "project": project["id"], "status": final["status"],
                       "final_kind": final["kind"], "sources": final["sources"],
                       "cost_usd": 0.0})
        return final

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
        final = d.get("final") or {}
        out["final"] = {k: final.get(k) for k in ("status", "kind", "path", "message")} if final else None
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
        elif self._done_tasks(project) and project.get("status") not in (
                "en cours", "planifié", "en attente de validation"):
            # Projet terminé avant l'assemblage (ou morceaux changés) : Milo
            # assemble le résultat final à l'ouverture, une seule fois.
            before = (project.get("final") or {}).get("signature")
            self._assemble(project)
            if (project.get("final") or {}).get("signature") != before:
                self._save(project)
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
        # Le résultat final assemblé par Milo d'abord : c'est lui que le
        # panneau de droite montre par défaut, pas les morceaux.
        final_file = ws / "resultat" / "index.html" if ws else None
        if final_file and final_file.is_file():
            try:
                content = final_file.read_text(encoding="utf-8", errors="replace")[:200000]
            except OSError:
                content = ""
            if content.strip():
                out.append({"name": "resultat/index.html", "final": True,
                            "source": "résultat final assemblé par Milo", "content": content})
        if ws and ws.is_dir():
            for f in self.project_files(project["id"]):
                if f["kind"] != "site" or f["path"] == "resultat/index.html" or len(out) >= 10:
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
            # Replis dans l'ordre des points forts pour ce type de tâche
            # (l'IA prévue au plan d'abord), le local illimité en dernier.
            ranked = [c["provider"] for c in self._rank_providers(
                task["type"], task["difficulty"], avail, prices, self.learning())]
            order = ranked or FREE_ROUTING.get(task["type"], FREE_ROUTING["general"])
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
            # Assemblage final : Milo récupère tous les morceaux des IA et
            # fabrique le résultat unique montré à droite. Pas d'assemblage
            # tant qu'une validation coûteuse est en attente (reprise ensuite).
            if self._done_tasks(project) and not any(
                    t["status"] == "en attente de validation" for t in project["tasks"]):
                self._assemble(project, complete)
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
        final = p.get("final") or {}
        return {"order_id": p["id"], "status": p["status"], "idea": p["idea"],
                "estimate_usd": p["estimate_usd"], "spent_usd": p.get("spent_usd", 0),
                "final": {k: final.get(k) for k in ("status", "kind", "path", "message")} if final else None,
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
