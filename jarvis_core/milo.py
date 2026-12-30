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
et Brain.pick_model. Le nouveau moteur est ici.

Accès distant : une file d'ordres authentifiée (jeton stocké dans le coffre de
clés, donc chiffré DPAPI sous Windows) permet à Muse, depuis le téléphone de
Maxence, de transmettre un ordre à Milo sur son PC via un réseau privé type
Tailscale. Le serveur distant est désactivé par défaut et lié à 127.0.0.1 par
défaut : il n'est jamais exposé publiquement sans réglage explicite.
"""
import base64
import hashlib
import io
import zipfile
import urllib.request
import html as _html
import json
import mimetypes
import re
import secrets
import datetime
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, quote

from .tls import https_opener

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

# Pages IA semi-automatiques (0.8.8) : une page web par IA dans le navigateur
# de Milo (profil persistant : Maxence se connecte une fois, la session reste).
# Milo prépare le prompt exact, Maxence décide d'envoyer et envoie lui-même,
# puis il colle le résultat dans Milo qui assemble. Aucune automatisation
# cachée dans les comptes grand public, aucun mot de passe vu ni stocké par
# Milo : les identifiants sont tapés par Maxence dans la page de l'IA.
DEFAULT_AI_PAGES = [
    {"id": "claude", "provider": "anthropic", "label": "Claude", "url": "https://claude.ai/new"},
    {"id": "chatgpt", "provider": "openai", "label": "ChatGPT", "url": "https://chatgpt.com/"},
    {"id": "gemini", "provider": "gemini", "label": "Gemini", "url": "https://gemini.google.com/app"},
    {"id": "qwen", "provider": "qwen", "label": "Qwen", "url": "https://chat.qwen.ai/"},
]
MANUAL_STATUSES = ("à envoyer", "en attente de ton clic Envoyer dans Edge",
                   "clique Récupérer le résultat", "envoyée, en attente du résultat",
                   "résultat reçu")
# 1.9.5 : quand le connecteur Edge est connecté, les pages IA déjà connectées
# (abonnements de Maxence, coût API 0) concourent vraiment en mode gratuit,
# selon les points forts. Préférence par type : le spécialiste de la fiche.
EDGE_PAGE_PREFERENCE = {
    "architecture": "anthropic", "review": "anthropic",
    "design": "openai", "writing": "openai",
    "image": "gemini", "longdoc": "gemini", "research": "gemini",
    "code": "qwen",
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


# Plafond de lecture/stockage d'une réponse d'IA (Edge, collée, API).
# Bug réel du test vélo (ordre 8ac5575438f6) : Gemini et Qwen arrivaient
# coupés à 4 000 caractères dans le statut distant, et le HTML assemblé
# était incomplet. Demande de Maxence : « illimité ou un truc énorme de
# façon que je l'atteigne jamais ». Donc 1 000 000 de caractères : garde
# technique anti-abus seulement, jamais atteinte en usage normal. Au-delà,
# on refuse en le disant, jamais de troncature silencieuse.
RESULT_MAX_CHARS = 1000000
ORDER_RESULT_MAX_CHARS = 1000000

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


def has_incomplete_html(text):
    """Vrai si la réponse contient du HTML commencé mais pas terminé
    (bloc ```html ou <html> sans </html>) : site coupé, pas jouable."""
    text = text or ""
    for candidate in _HTML_FENCE.findall(text):
        low = candidate.lower()
        if ("<html" in low or "<!doctype" in low or "<body" in low
                or "<script" in low) and "</html" not in low:
            return True
    low = text.lower()
    if ("<!doctype" in low or "<html" in low) and "</html" not in low:
        return True
    # Bloc de code jamais fermé après un début de page HTML.
    if "```html" in low and "</html" not in low:
        return True
    return False


# 1.9.10 : réparation locale d'abord. Demande de Maxence : « Et Milo il
# veut pas réparer le code tout seul ? Il est obligé de le redonner. Il
# peut pas le faire tout seul genre. » Cas réel : jeu vélo Qwen, faute
# RYON au lieu de RAYON -> ReferenceError au démarrage de partie, écran
# bleu. Milo détecte localement (analyse statique, 0 token), corrige les
# fautes évidentes par règles, puis demande au modèle local Ollama
# (gratuit) si besoin, re-valide, et ne renvoie aux IA externes (Edge)
# que si la réparation locale a échoué.
_JS_KEYWORDS = set(
    "break case catch class const continue debugger default delete do else "
    "export extends false finally for function if import in instanceof new "
    "null return super switch this throw true try typeof var void while "
    "with yield let static await async of get set from as".split())
_JS_GLOBALS = set(
    "window document console Math JSON Object Array String Number Boolean "
    "Date Promise Set Map WeakMap WeakSet Symbol Error TypeError RangeError "
    "ReferenceError SyntaxError RegExp parseInt parseFloat isNaN isFinite "
    "encodeURIComponent decodeURIComponent encodeURI decodeURI setTimeout "
    "setInterval clearTimeout clearInterval requestAnimationFrame "
    "cancelAnimationFrame localStorage sessionStorage navigator location "
    "history alert confirm prompt fetch URL URLSearchParams Blob FileReader "
    "Image Audio AudioContext webkitAudioContext canvas performance "
    "devicePixelRatio innerWidth innerHeight addEventListener "
    "removeEventListener getComputedStyle CustomEvent Event KeyboardEvent "
    "MouseEvent PointerEvent HTMLElement Element Node THREE Chart marked "
    "React ReactDOM Babel mermaid katex undefined NaN Infinity globalThis "
    "self top parent frames postMessage structuredClone queueMicrotask "
    "atob btoa TextEncoder TextDecoder Intl Reflect Proxy WeakRef "
    "ArrayBuffer Uint8Array Uint16Array Uint32Array Int8Array Int16Array "
    "Int32Array Float32Array Float64Array DataView BigInt".split())
_JS_TOKEN = re.compile(
    r"//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\""
    r"|`(?:\\.|[^`\\])*`|/(?:\\.|[^/\\\n])+/([gimsuy]*)"
    r"|[A-Za-z_$][\w$]*|\d[\w.]*|\S", re.S)


def _js_scripts(page):
    """Blocs <script> inline d'une page (sans src externe)."""
    return re.findall(r"<script(?![^>]*\bsrc\s*=)[^>]*>(.*?)</script\s*>",
                      page or "", re.I | re.S)


def _js_defined_names(code):
    """Noms définis dans un script : const/let/var (dont déstructuration
    simple), function + paramètres, flèches, catch, class, import."""
    stripped = re.sub(r"//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\""
                      r"|`(?:\\.|[^`\\])*`", " ", code, flags=re.S)
    defined = set()
    for m in re.finditer(r"\b(?:const|let|var)\s+([^;=]+?)(?=[;\n]|$)", stripped):
        decl = m.group(1)
        # Découpe les déclarations multiples au niveau supérieur.
        depth, part = 0, ""
        parts = []
        for ch in decl:
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            if ch == "," and depth == 0:
                parts.append(part); part = ""
            else:
                part += ch
        parts.append(part)
        for part in parts:
            head = part.split("=")[0].strip()
            if head.startswith(("{", "[")):
                for name in re.findall(r"[A-Za-z_$][\w$]*", head):
                    defined.add(name)
            else:
                m2 = re.match(r"([A-Za-z_$][\w$]*)", head)
                if m2:
                    defined.add(m2.group(1))
    for m in re.finditer(r"\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)?\s*\(([^)]*)\)", stripped):
        if m.group(1):
            defined.add(m.group(1))
        for name in re.findall(r"[A-Za-z_$][\w$]*", m.group(2)):
            defined.add(name)
    for m in re.finditer(r"\(([^()]*)\)\s*=>", stripped):
        for name in re.findall(r"[A-Za-z_$][\w$]*", m.group(1)):
            defined.add(name)
    for m in re.finditer(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*=>", stripped):
        defined.add(m.group(1))
    for m in re.finditer(r"\bcatch\s*\(\s*([A-Za-z_$][\w$]*)", stripped):
        defined.add(m.group(1))
    for m in re.finditer(r"\bclass\s+([A-Za-z_$][\w$]*)", stripped):
        defined.add(m.group(1))
    for m in re.finditer(r"\bimport\s+([^;]+?)\s+from\b", stripped):
        for name in re.findall(r"[A-Za-z_$][\w$]*", m.group(1)):
            if name != "as":
                defined.add(name)
    for m in re.finditer(r"\bfor\s*\(\s*(?:const|let|var)\s+([A-Za-z_$][\w$]*)", stripped):
        defined.add(m.group(1))
    # Affectations globales implicites (x = ...) et propriétés window.x.
    for m in re.finditer(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*=(?![=>])", stripped):
        defined.add(m.group(1))
    for m in re.finditer(r"\bwindow\.([A-Za-z_$][\w$]*)\s*=", stripped):
        defined.add(m.group(1))
    return defined


def _levenshtein(a, b):
    if abs(len(a) - len(b)) > 2:
        return 3
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def find_js_typos(page):
    """Fautes de frappe probables : identifiant utilisé, jamais défini,
    mais très proche d'un nom défini (RYON vs RAYON). Renvoie une liste
    de (faute, correction). Volontairement prudent : seuls les cas évidents
    (distance <= 2, ou casse différente) sont signalés, pour ne jamais
    « réparer » du code sain."""
    typos = {}
    for code in _js_scripts(page):
        defined = _js_defined_names(code)
        if not defined:
            continue
        stripped = re.sub(r"//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\""
                          r"|`(?:\\.|[^`\\])*`", " ", code, flags=re.S)
        for m in re.finditer(r"[A-Za-z_$][\w$]*", stripped):
            name = m.group(0)
            if (name in defined or name in _JS_KEYWORDS or name in _JS_GLOBALS
                    or len(name) < 3 or name in typos):
                continue
            before = stripped[:m.start()].rstrip()
            after = stripped[m.end():].lstrip()
            if before.endswith("."):          # propriété : obj.RYON
                continue
            if after.startswith(":") and not after.startswith("::"):
                continue                      # clé d'objet { RYON: 1 }
            if before.endswith(("function", "class", "const", "let", "var")):
                continue
            best, best_d = None, 3
            for cand in defined:
                if cand.lower() == name.lower() and cand != name:
                    best, best_d = cand, 0
                    break
                d = _levenshtein(name, cand)
                if d < best_d:
                    best, best_d = cand, d
            if best and best_d <= 2:
                typos[name] = best
    return sorted(typos.items())


def _replace_js_identifier(page, old, new):
    """Remplace un identifiant dans les scripts inline seulement, hors
    chaînes/commentaires et hors propriétés (obj.old inchangé)."""
    def fix_code(code):
        out, last = [], 0
        for m in _JS_TOKEN.finditer(code):
            tok = m.group(0)
            if tok == old:
                before = code[:m.start()].rstrip()
                if not before.endswith("."):
                    out.append(code[last:m.start()]); out.append(new)
                    last = m.end()
        out.append(code[last:])
        return "".join(out)
    return re.sub(r"(<script(?![^>]*\bsrc\s*=)[^>]*>)(.*?)(</script\s*>)",
                  lambda m: m.group(1) + fix_code(m.group(2)) + m.group(3),
                  page or "", flags=re.I | re.S)


def repair_html_by_rules(page):
    """Réparation locale par règles (0 token) : fautes de frappe
    d'identifiant évidentes. Boucle bornée à 2 passes. Renvoie
    (page, corrections en français simple)."""
    fixes = []
    for _ in range(2):
        typos = find_js_typos(page)
        if not typos:
            break
        for old, new in typos:
            page = _replace_js_identifier(page, old, new)
            fixes.append(f"faute de frappe {old} → {new}")
    return page, fixes


def validate_html_page(page):
    """Contrôle local d'une page finale : liste de problèmes en français
    simple (vide = page saine). Bug réel : « le jeu ne se lance pas » avec
    un aperçu blanc silencieux. On vérifie </html>, les balises script
    fermées, l'équilibre de base du JavaScript inline (accolades,
    parenthèses, crochets hors chaînes/commentaires) et les scripts
    externes : l'aperçu sandboxé n'autorise que cdnjs/jsDelivr/unpkg,
    tout le reste est bloqué et le jeu ne démarrera pas."""
    problems = []
    low = (page or "").lower()
    if "</html" not in low:
        problems.append("HTML incomplet : pas de </html>, le code est coupé")
    opens = len(re.findall(r"<script\b", low))
    closes = low.count("</script")
    if opens > closes:
        problems.append("balise <script> jamais fermée : JavaScript coupé")
    for src in re.findall(r"<script[^>]+src\s*=\s*[\"']([^\"']+)", page or "", re.I):
        host = (urlparse(src).hostname or "").lower()
        if host and host not in ("cdnjs.cloudflare.com", "cdn.jsdelivr.net", "unpkg.com"):
            problems.append(f"script externe bloqué dans l'aperçu ({host}) : "
                            "tout doit être dans le fichier, ou venir de cdnjs/jsDelivr/unpkg")
    for code in re.findall(r"<script(?![^>]*\bsrc\s*=)[^>]*>(.*?)</script\s*>",
                           page or "", re.I | re.S):
        stripped = re.sub(r"//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`",
                          "", code, flags=re.S)
        for a, b, label in (("{", "}", "accolades"), ("(", ")", "parenthèses"),
                            ("[", "]", "crochets")):
            if stripped.count(a) != stripped.count(b):
                problems.append(f"JavaScript cassé : {label} déséquilibrées "
                                f"({stripped.count(a)} ouvrantes, {stripped.count(b)} fermantes)")
                break
    for old_name, new_name in find_js_typos(page):
        problems.append(f"JavaScript cassé : {old_name} n'existe pas "
                        f"(faute de frappe ? {new_name} existe)")
    return problems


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
        # Connecteur Edge (1.9.4) : file de commandes éphémère, en mémoire
        # seulement. Une commande n'existe que parce que Maxence vient de
        # cliquer « Envoyer dans Edge » ou « Récupérer le résultat dans Edge » dans
        # Milo ; elle expire vite si l'extension ne répond pas, pour ne
        # jamais remplir une page plus tard sans qu'il s'y attende.
        self._edge_cond = threading.Condition()
        self._edge_queue = []
        self._edge_results = {}
        # Commandes en attente de réponse : id -> profil/compte destinataire.
        # Une réponse venue d'un autre profil Edge ne valide jamais la tâche.
        self._edge_pending = {}
        self._edge_last_seen = 0.0
        self._edge_waiting = 0
        # 1.9.6 : un profil Edge = une instance de l'extension (id + nom
        # choisis dans la fenêtre de l'extension). Deux comptes de la même
        # IA vivent dans deux profils Edge ; une commande adressée au
        # secondaire ne peut jamais être prise par le principal.
        self._edge_profiles = {}
        threading.Thread(target=self._scheduler_loop, daemon=True,
                         name="milo-agents").start()

    # ------------------------------------------------------------------ réglages
    def free_mode(self):
        return self.settings.get("milo_free_mode", True) is not False

    def edge_pages_setting(self):
        """Réglage « utiliser les pages Edge en mode gratuit » (défaut : oui)."""
        return self.settings.get("milo_edge_pages_free", True) is not False

    # 1.9.8 : pause par IA. Maxence n'a plus de tokens Claude et ne veut
    # plus voir Claude en cadrage/revue de chaque projet. Réglage durable
    # « Mettre Claude en pause » (Modèles, un clic, réversible quand les
    # tokens reviennent) + détection dans l'idée (« sans Claude », « pas
    # de tokens Claude »…) qui exclut l'IA pour ce projet même sans réglage.
    _PAUSE_NAMES = {"anthropic": r"claude", "openai": r"chatgpt|chat gpt",
                    "gemini": r"gemini", "qwen": r"qwen"}

    _PAUSE_ALIASES = {"anthropic": "anthropic", "claude": "anthropic",
                      "openai": "openai", "chatgpt": "openai", "gpt": "openai",
                      "gemini": "gemini", "qwen": "qwen",
                      "ollama": "ollama", "local": "ollama"}

    def paused_providers(self, idea=""):
        paused = {self._PAUSE_ALIASES[str(p).strip().lower()]
                  for p in (self.settings.get("milo_paused_providers") or [])
                  if str(p).strip().lower() in self._PAUSE_ALIASES}
        text = (idea or "").lower()
        for pid, name in self._PAUSE_NAMES.items():
            if re.search(rf"\b(sans|pas de|plus de|aucun|enlever|enlève|enleve|retirer|retire|"
                         rf"exclure|exclus|ne pas utiliser|n'utilise pas)\b[^.;]{{0,30}}\b({name})\b", text) \
                    or re.search(rf"\b({name})\b[^.;]{{0,20}}\ben pause\b", text) \
                    or re.search(rf"\b(pas|plus) de tokens?\b[^.;]{{0,20}}\b({name})\b", text):
                paused.add(pid)
        return paused

    def edge_pages_active(self):
        """Pages Edge utilisables pour la répartition : réglage activé ET
        extension appairée et connectée (vue récemment par le pont local)."""
        return self.edge_pages_setting() and self.edge_status()["connected"]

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

    # -------------------------------------------------- pages IA semi-automatiques
    @staticmethod
    def _clean_ai_page(label, url, provider="", page_id=""):
        label = str(label or "").strip()[:60]
        url = str(url or "").strip()[:500]
        u = urlparse(url)
        if not label:
            raise ValueError("Donnez un nom à cette page IA.")
        if u.scheme != "https" or not u.netloc or u.username or u.password:
            raise ValueError("Adresse refusée : il faut une adresse https officielle, "
                             "sans identifiant ni mot de passe dans l'adresse.")
        pid = re.sub(r"[^a-z0-9-]+", "-", (page_id or label).lower()).strip("-")[:40] or "ia"
        return {"id": pid, "provider": provider if provider in PROVIDER_LABELS else "",
                "label": label, "url": url}

    @staticmethod
    def _prefer_system_browser(page):
        """Google refuse la connexion dans un navigateur piloté/intégré
        (« ce navigateur n'est pas assez sécurisé ») : pour Gemini/Google,
        on met en avant l'ouverture dans le navigateur habituel de Maxence,
        déjà connecté. Aucun contournement : c'est son vrai navigateur."""
        host = (urlparse(str(page.get("url") or "")).hostname or "").lower()
        return page.get("provider") == "gemini" or host == "google.com" \
            or host.endswith(".google.com")

    def ai_pages(self):
        """Pages IA : les officielles + celles ajoutées par Maxence (nom + adresse)."""
        pages = [dict(p) for p in DEFAULT_AI_PAGES]
        seen = {p["id"] for p in pages}
        for raw in self.settings.get("milo_ai_pages") or []:
            if not isinstance(raw, dict):
                continue
            try:
                page = self._clean_ai_page(raw.get("label"), raw.get("url"),
                                           str(raw.get("provider") or ""), str(raw.get("id") or ""))
            except ValueError:
                continue
            if page["id"] in seen:
                page["id"] = page["id"] + "-2"
            seen.add(page["id"])
            pages.append(page)
        for page in pages:
            page["prefer_system_browser"] = self._prefer_system_browser(page)
        return {"pages": pages, "accounts": self.ai_accounts(), "edge": self.edge_status(),
                "note": "Le plus simple : « Ouvrir dans mon navigateur » ouvre la page "
                        "dans votre Edge habituel, là où vous êtes déjà connecté à vos "
                        "IA. Milo ne prend ni vos cookies ni votre mot de passe et ne "
                        "pilote pas votre Edge en cachette : il prépare le prompt, vous "
                        "l'envoyez vous-même dans Edge, puis vous collez le résultat "
                        "dans Milo. « Se connecter dans Milo » reste possible : une "
                        "vraie fenêtre s'ouvre avec le profil séparé de Milo, vous vous "
                        "connectez vous-même, et la session reste ensuite dans Milo. "
                        "Google refuse souvent la connexion dans un navigateur piloté "
                        "(« pas assez sécurisé ») : dans ce cas, votre Edge déjà "
                        "connecté est la solution."}

    def add_ai_page(self, label, url):
        page = self._clean_ai_page(label, url)
        custom = [p for p in (self.settings.get("milo_ai_pages") or []) if isinstance(p, dict)]
        if any(str(p.get("url") or "") == page["url"] for p in custom + DEFAULT_AI_PAGES):
            raise ValueError("Cette page IA est déjà dans la liste.")
        custom.append(page)
        self.settings.update({"milo_ai_pages": custom})
        return self.ai_pages()

    # -------------------------------------------------- comptes par IA (1.9.6)
    # Maxence peut avoir deux comptes pour la même IA (ex. Claude principal
    # payant, Claude secondaire gratuit quand il n'a plus de tokens). Chaque
    # compte vit dans un profil Edge distinct, avec l'extension Milo
    # installée/appairée dans ce profil. La répartition choisit l'IA selon
    # ses points forts ; le COMPTE reste le choix manuel de Maxence, en un
    # clic au moment d'envoyer. Aucune détection de limite, aucune bascule
    # automatique en cachette : Milo ne contourne rien, Maxence décide.
    @staticmethod
    def _clean_profile_id(value):
        return re.sub(r"[^A-Za-z0-9-]+", "-", str(value or "")).strip("-")[:80]

    def _edge_profile_view(self):
        now = time.time()
        out = []
        for pid, prof in sorted(self._edge_profiles.items(),
                                key=lambda kv: str(kv[1].get("label") or kv[0]).lower()):
            connected = prof.get("waiting", 0) > 0 or (now - prof.get("last_seen", 0)) < 25
            out.append({"id": pid, "label": prof.get("label") or "Profil Edge",
                        "connected": connected, "last_seen": prof.get("last_seen") or None})
        return out

    def ai_accounts(self):
        """Comptes configurés par IA, état de connexion par profil Edge.

        Par défaut : un compte « principal » par IA. Les comptes ajoutés
        (secondaire…) sont stockés dans milo_ai_accounts ; le principal
        reste toujours là, renommable, jamais supprimable par erreur.
        """
        profiles = {p["id"]: p for p in self._edge_profile_view()}
        accounts, seen = [], set()
        for page in DEFAULT_AI_PAGES:
            pid = page["provider"]
            accounts.append({"id": f"{pid}-principal", "provider": pid,
                             "label": f"{PROVIDER_LABELS[pid]} principal",
                             "profile_id": "", "is_default": True,
                             "page_id": page["id"], "page_url": page["url"]})
            seen.add(f"{pid}-principal")
        for raw in self.settings.get("milo_ai_accounts") or []:
            if not isinstance(raw, dict):
                continue
            pid = str(raw.get("provider") or "")
            if pid not in self.EDGE_SITES:
                continue
            label = str(raw.get("label") or "").strip()[:60]
            if not label:
                continue
            aid = re.sub(r"[^a-z0-9-]+", "-", str(raw.get("id") or label).lower()).strip("-")[:50]
            if not aid:
                continue
            page = next(p for p in DEFAULT_AI_PAGES if p["provider"] == pid)
            entry = {"id": aid, "provider": pid, "label": label,
                     "profile_id": self._clean_profile_id(raw.get("profile_id")),
                     "is_default": bool(raw.get("is_default")) or aid == f"{pid}-principal",
                     "page_id": page["id"], "page_url": page["url"]}
            if aid in seen:  # principal renommé / profil relié : on remplace
                accounts = [entry if a["id"] == aid else a for a in accounts]
            else:
                seen.add(aid)
                accounts.append(entry)
        # Profil déjà relié à un AUTRE compte de la même IA : il ne peut
        # jamais servir pour ce compte-ci (le principal ne part pas dans
        # le profil du secondaire, ni l'inverse).
        linked = {}
        for acc in accounts:
            if acc["profile_id"]:
                linked.setdefault(acc["provider"], {})[acc["profile_id"]] = acc["id"]
        for acc in accounts:
            prof = profiles.get(acc["profile_id"]) if acc["profile_id"] else None
            acc["profile_label"] = prof["label"] if prof else ""
            if prof:
                acc["connected"] = prof["connected"]
                acc["state_label"] = (f"connecté (profil Edge « {prof['label']} »)"
                                      if prof["connected"] else
                                      f"profil Edge « {prof['label']} » fermé ou extension absente")
            elif acc["profile_id"]:
                acc["connected"] = False
                acc["state_label"] = "profil Edge pas encore vu : ouvre ce profil Edge avec l'extension Milo"
            elif acc["is_default"]:
                # Principal pas encore relié à un profil précis : on ne le
                # dit connecté que si UN seul profil éligible est ouvert.
                # Plusieurs profils ouverts (ou seulement celui du
                # secondaire) = ambigu : Milo refuse plutôt que deviner.
                eligible = [pr for pr in profiles.values() if pr["connected"]
                            and linked.get(acc["provider"], {}).get(pr["id"], acc["id"]) == acc["id"]]
                if len(eligible) == 1:
                    acc["connected"] = True
                    acc["state_label"] = (f"connecté (profil Edge « {eligible[0]['label']} » ; "
                                          "relie ce compte à ce profil pour verrouiller)")
                elif len(eligible) > 1:
                    acc["connected"] = False
                    acc["state_label"] = ("plusieurs profils Edge ouverts : relie ce compte à son "
                                          "profil Edge ci-dessus, sinon Milo ne sait pas où envoyer")
                elif any(pr["connected"] for pr in profiles.values()):
                    acc["connected"] = False
                    acc["state_label"] = ("le profil Edge ouvert est celui d'un autre compte : "
                                          "ouvre le profil de ce compte ou relie-le ci-dessus")
                else:
                    acc["connected"] = False
                    acc["state_label"] = "profil Edge habituel non appairé ou Edge fermé"
            else:
                acc["connected"] = False
                acc["state_label"] = "pas encore relié à un profil Edge"
        return accounts

    def _save_accounts(self, accounts):
        keep = [{k: a.get(k, "") for k in ("id", "provider", "label", "profile_id")}
                | {"is_default": bool(a.get("is_default"))} for a in accounts]
        self.settings.update({"milo_ai_accounts": keep})

    def add_ai_account(self, provider, label, profile_id=""):
        provider = str(provider or "")
        if provider not in self.EDGE_SITES:
            raise ValueError("Compte secondaire possible pour Claude, ChatGPT, Gemini et Qwen.")
        label = str(label or "").strip()[:60]
        if not label:
            raise ValueError("Donnez un nom à ce compte, par exemple « Claude secondaire ».")
        accounts = self.ai_accounts()
        if any(a["provider"] == provider and a["label"].lower() == label.lower()
               for a in accounts):
            raise ValueError(f"Un compte « {label} » existe déjà pour cette IA : choisissez un autre nom.")
        aid = re.sub(r"[^a-z0-9-]+", "-", label.lower()).strip("-")[:50] or f"{provider}-compte"
        base, n = aid, 2
        while any(a["id"] == aid for a in accounts):
            aid = f"{base}-{n}"; n += 1
        accounts.append({"id": aid, "provider": provider, "label": label,
                         "profile_id": self._clean_profile_id(profile_id),
                         "is_default": False})
        self._save_accounts(accounts)
        return self.ai_pages()

    def update_ai_account(self, account_id, label=None, profile_id=None):
        accounts = self.ai_accounts()
        acc = next((a for a in accounts if a["id"] == str(account_id or "")), None)
        if not acc:
            raise ValueError("Compte introuvable dans Pages IA.")
        if label is not None:
            label = str(label).strip()[:60]
            if not label:
                raise ValueError("Le nom du compte ne peut pas être vide.")
            if any(a["id"] != acc["id"] and a["provider"] == acc["provider"]
                   and a["label"].lower() == label.lower() for a in accounts):
                raise ValueError(f"Un compte « {label} » existe déjà pour cette IA.")
            acc["label"] = label
        if profile_id is not None:
            acc["profile_id"] = self._clean_profile_id(profile_id)
        self._save_accounts(accounts)
        return self.ai_pages()

    def delete_ai_account(self, account_id):
        accounts = self.ai_accounts()
        acc = next((a for a in accounts if a["id"] == str(account_id or "")), None)
        if not acc:
            raise ValueError("Compte introuvable dans Pages IA.")
        if acc["is_default"]:
            raise ValueError("Le compte principal reste toujours là : tu peux le renommer, pas le supprimer.")
        self._save_accounts([a for a in accounts if a["id"] != acc["id"]])
        return self.ai_pages()

    def _resolve_account(self, provider, account_id=""):
        accounts = [a for a in self.ai_accounts() if a["provider"] == provider]
        if account_id:
            acc = next((a for a in accounts if a["id"] == str(account_id)), None)
            if not acc:
                raise ValueError("Ce compte n'existe plus dans Pages IA : choisis un compte de la liste, "
                                 "ou utilise le copier/coller.")
            return acc
        return next((a for a in accounts if a["is_default"]), accounts[0] if accounts else None)

    def _resolve_target_profile(self, provider, account):
        """Profil Edge destinataire d'une commande, sans deviner.

        Compte relié -> son profil. Compte principal non relié -> le seul
        profil connecté qui n'est pas relié à un autre compte de la même
        IA ; s'il y en a plusieurs, ou seulement celui du secondaire, on
        refuse en français simple plutôt qu'envoyer au mauvais compte.
        Aucun profil connecté -> "" (l'appelant donne l'erreur habituelle).
        """
        if not account:
            return ""
        if account.get("profile_id"):
            return account["profile_id"]
        if not account.get("is_default"):
            raise ValueError(f"« {account['label']} » n'est pas encore relié à un profil Edge : "
                             "ouvre ce profil Edge avec l'extension Milo appairée, puis dans Milo "
                             "Navigateur → Pages IA, relie ce compte à ce profil. "
                             "Ou choisis le compte principal, ou utilise le copier/coller.")
        linked = {a["profile_id"]: a["id"] for a in self.ai_accounts()
                  if a["provider"] == provider and a.get("profile_id")}
        profiles = self._edge_profile_view()
        eligible = [pr for pr in profiles if pr["connected"]
                    and linked.get(pr["id"], account["id"]) == account["id"]]
        if len(eligible) == 1:
            return eligible[0]["id"]
        if len(eligible) > 1:
            raise ValueError(
                f"Plusieurs profils Edge sont ouverts et « {account['label']} » n'est pas "
                "relié au sien : dans Milo, Navigateur → Pages IA, relie ce compte à son "
                "profil Edge, puis réessaie. Milo n'envoie rien au hasard dans un autre compte.")
        if not profiles and (time.time() - self._edge_last_seen) < 25:
            raise ValueError(
                "L'extension Edge répond sans dire quel profil elle est (ancienne version ?) : "
                "dans Edge, page des extensions, clique le bouton recharger de l'extension "
                "« Milo — connecteur Edge », puis réessaie. Rien n'a été envoyé.")
        if any(pr["connected"] for pr in profiles):
            raise ValueError(
                f"Le profil Edge ouvert n'est pas celui de « {account['label']} » (c'est celui "
                "d'un autre compte) : ouvre le profil Edge de ce compte, ou relie ce compte "
                "à son profil dans Navigateur → Pages IA. Rien n'a été envoyé.")
        return ""

    def _page_candidates(self, task_type, learned, difficulty="moyenne", edge_active=False,
                         excluded=frozenset()):
        """Candidats « page IA » : envoi par Maxence, coût API 0.

        Sans Edge : pénalité d'effort, une page ne remplace l'API gratuite
        que si son point fort est nettement supérieur (choix manuel possible).
        Avec Edge connecté (1.9.5) : les pages Claude, ChatGPT, Gemini et
        Qwen déjà connectées dans Edge concourent vraiment selon les fiches
        points forts, même en mode gratuit (abonnement, coût API 0), avec
        une préférence pour le spécialiste du type de tâche. Cadrage/revue
        facile : le local reste devant (illimité, privé).
        """
        fiches = self.strengths()
        out = []
        accounts_by_provider = {}
        for acc in self.ai_accounts():
            accounts_by_provider.setdefault(acc["provider"], []).append(acc)
        seen_providers = set()
        for page in self.ai_pages()["pages"]:
            if page["provider"] in seen_providers:
                continue  # une tâche par IA ; le compte se choisit au clic
            seen_providers.add(page["provider"])
            pid = page["provider"]
            if pid in excluded:
                continue  # IA en pause : aucune tâche, ni API ni Page Edge
            if pid not in fiches:
                continue
            strength = float(fiches[pid]["scores"].get(task_type, 5))
            adj = float((learned["adjustments"].get(f"{task_type}|{pid}") or {}).get("adjustment", 0))
            score = strength * 10 + float(fiches[pid].get("vitesse_score", 3)) * 0.5 + adj
            if edge_active:
                score -= 2  # petit effort : ton clic Envoyer dans Edge
                if EDGE_PAGE_PREFERENCE.get(task_type) == pid:
                    score += 8  # le spécialiste de ce type, via sa page Edge
                if difficulty == "facile" and task_type in ("architecture", "review", "general"):
                    score -= 35  # cadrage/revue simple : local d'abord
            else:
                score -= 12
            out.append({"provider": pid, "label": page["label"],
                        "model": "page Edge (ton clic Envoyer)" if edge_active else "page web (envoi manuel)",
                        "channel": "page", "channel_label": "Page Edge" if edge_active else "Page IA",
                        "via_edge": bool(edge_active),
                        "page_id": page["id"], "page_url": page["url"],
                        "accounts": accounts_by_provider.get(pid, []),
                        "account_id": (accounts_by_provider.get(pid) or [{}])[0].get("id", ""),
                        "account_label": (accounts_by_provider.get(pid) or [{}])[0].get("label", ""),
                        "tier": 0, "estimate_usd": 0.0, "strength": strength,
                        "adjustment": adj, "score": round(score, 2)})
        return sorted(out, key=lambda c: -c["score"])

    def _apply_candidate(self, task, cand):
        task["provider"] = cand["provider"]
        task["model"] = cand["model"]
        task["tier"] = cand.get("tier", 0)
        task["channel"] = cand.get("channel", "api")
        task["channel_label"] = cand.get("channel_label") or (
            "Page Edge" if task["channel"] == "page" else "API")
        task["via_edge"] = bool(cand.get("via_edge"))
        task["page_id"] = cand.get("page_id", "")
        task["page_url"] = cand.get("page_url", "")
        task["accounts"] = cand.get("accounts", [])
        task["account_id"] = cand.get("account_id", "")
        task["account_label"] = cand.get("account_label", "")
        task["estimate_usd"] = 0.0 if (self.free_mode() or task["channel"] == "page") else cand["estimate_usd"]
        why = self._why(task["type"], cand)
        if task["channel"] == "page":
            why += (" Via sa page Edge déjà connectée : Milo remplit le prompt, "
                    "tu cliques Envoyer, coût API 0." if task.get("via_edge") else
                    " Envoi manuel via sa page IA : Milo prépare le prompt, "
                    "vous envoyez, coût API 0.")
            task["manual_status"] = "à envoyer"
            task["edge_sent_confirmed_at"] = None
            task["edge_filled_at"] = None
            if not str(task.get("status", "")).startswith("terminée"):
                task["status"] = "à envoyer"
        else:
            task["manual_status"] = ""
            if task.get("status") in MANUAL_STATUSES:
                task["status"] = "à faire"
        task["why"] = why
        return task

    def _task_prompt(self, project, task):
        return self._brief(project, task)

    def _find_task(self, project, task_id):
        task = next((t for t in project.get("tasks") or [] if t["id"] == task_id), None)
        if not task:
            raise ValueError("Tâche introuvable.")
        return task

    def _project_paused(self, project):
        """IA en pause pour ce projet, revérifiées maintenant : réglage
        global actuel + pause propre au projet (ex. « sans Claude »)."""
        paused = self.paused_providers()
        for raw in (project or {}).get("paused_providers") or []:
            pid = self._PAUSE_ALIASES.get(str(raw).strip().lower())
            if pid:
                paused.add(pid)
        return paused

    def _check_edge_task_ready(self, project, task, action="envoyer", edge=True):
        """Verrou backend avant « Envoyer dans Edge » / « Récupérer le
        résultat dans Edge » (et le secours préparer/marquer envoyé).

        Revérifié au moment du clic, pas seulement à la planification :
        - l'IA de la tâche n'est pas en pause (réglage actuel + projet) ;
        - en mode gratuit, les pages Edge sont toujours autorisées
          (Edge seulement : le secours copier/coller reste possible) ;
        - toutes les tâches dont elle dépend sont terminées, sinon le
          prompt partirait sans leurs résultats.
        Rien n'est envoyé ni récupéré si le verrou refuse."""
        provider = task.get("provider") or ""
        label = PROVIDER_LABELS.get(provider, provider or "Cette IA")
        if provider in self._project_paused(project):
            raise ValueError(
                f"{label} est en pause : Milo n'envoie rien à {label} et ne "
                f"récupère rien chez elle. Réactive {label} dans Modèles si tu "
                "veux, ou choisis une autre IA pour cette tâche. "
                "Rien n'a été envoyé.")
        if edge and self.free_mode() and not self.edge_pages_setting():
            raise ValueError(
                "Mode gratuit actif et pages Edge désactivées dans les réglages : "
                "Milo n'envoie rien dans Edge. Réactive « Utiliser les pages Edge "
                "en mode gratuit » dans Modèles, ou utilise le copier/coller. "
                "Rien n'a été envoyé.")
        by_id = {t["id"]: t for t in project.get("tasks") or []}
        waiting = []
        for dep_id in task.get("depends_on") or []:
            dep = by_id.get(dep_id)
            if dep is None or not str(dep.get("status", "")).startswith("terminée"):
                waiting.append(f"« {dep['title']} »" if dep else f"« {dep_id} »")
        if waiting:
            verb = "récupérer le résultat" if action == "récupérer" else "envoyer cette tâche"
            raise ValueError(
                f"Pas encore : cette tâche attend d'abord {', '.join(waiting)}. "
                f"Termine d'abord ces tâches, puis clique à nouveau pour {verb} "
                "dans Edge. Rien n'a été envoyé.")

    def set_task_channel(self, pid, task_id, channel, provider=""):
        """Choix par tâche : API ou page IA, quand les deux existent."""
        if channel not in ("api", "page"):
            raise ValueError("Canal attendu : « api » ou « page ».")
        project = self.get(pid)
        if not project:
            raise ValueError("Projet Milo introuvable.")
        task = self._find_task(project, task_id)
        if str(task.get("status", "")).startswith("terminée"):
            raise ValueError("Cette tâche est déjà terminée.")
        paused = self._project_paused(project)
        if provider and provider in paused:
            label = PROVIDER_LABELS.get(provider, provider)
            raise ValueError(f"{label} est en pause : aucune tâche pour elle, "
                             "ni API ni Page Edge. Réactive-la dans Modèles "
                             "ou choisis une autre IA.")
        cands = [c for c in task.get("candidates") or []
                 if c.get("channel", "api") == channel
                 and c.get("provider") not in paused]
        if channel == "api" and self.free_mode():
            # Ancien plan payant : en mode gratuit, l'API ne peut être
            # que locale/gratuite (la Page Edge reste l'abonnement).
            cands = [c for c in cands
                     if free_models(c.get("provider"), [c.get("model") or ""])]
        if provider:
            cands = [c for c in cands if c.get("provider") == provider] or cands
        if not cands:
            raise ValueError("Aucune IA disponible sur ce canal pour cette tâche "
                             "(clé API manquante, ou pas de page IA pour ce type).")
        self._apply_candidate(task, cands[0])
        task["prompt"] = self._task_prompt(project, task)
        task["error"] = ""
        project["estimate_usd"] = round(sum(t.get("estimate_usd", 0) for t in project["tasks"]), 6)
        if channel == "page" and project["status"] not in ("terminé",):
            project["status"] = "en attente d'envoi manuel"
        self._save(project)
        return project

    def prepare_task(self, pid, task_id, fetch=False):
        """Prépare l'envoi manuel (ou « va chercher le résultat »).

        Renvoie la page IA à ouvrir et le prompt exact à copier. Milo ne lit
        jamais le compte : Maxence colle, envoie, puis rapporte le résultat.
        """
        project = self.get(pid)
        if not project:
            raise ValueError("Projet Milo introuvable.")
        task = self._find_task(project, task_id)
        if task.get("channel") != "page":
            raise ValueError("Cette tâche est en canal API : basculez-la en page IA d'abord.")
        self._check_edge_task_ready(project, task,
                                    "récupérer" if fetch else "envoyer",
                                    edge=False)
        task["prompt"] = self._task_prompt(project, task)
        if not fetch and task.get("manual_status") not in (
                "envoyée, en attente du résultat", "résultat reçu",
                "en attente de ton clic Envoyer dans Edge", "clique Récupérer le résultat"):
            task["manual_status"] = "à envoyer"
            task["status"] = "à envoyer"
        self._save(project)
        return {"project_id": pid, "task_id": task_id, "provider": task["provider"],
                "label": PROVIDER_LABELS.get(task["provider"], task["provider"]),
                "page_id": task.get("page_id", ""), "page_url": task.get("page_url", ""),
                "account_id": task.get("account_id", ""),
                "account_label": task.get("account_label", ""),
                "accounts": [a for a in self.ai_accounts()
                             if a["provider"] == task.get("provider")],
                "prompt": task["prompt"], "manual_status": task.get("manual_status", ""),
                "fetch": bool(fetch),
                "message": ("Page IA rouverte : copiez le résultat de l'IA, puis collez-le "
                            "dans Milo ci-dessous. Milo ne lit pas votre compte." if fetch else
                            "Prompt préparé : copiez-le, collez-le dans la page de l'IA, "
                            "puis envoyez vous-même si vous êtes d'accord.")}

    def mark_task_sent(self, pid, task_id):
        """« J'ai cliqué Envoyer dans Edge » : confirmation explicite de
        Maxence que le prompt a bien été envoyé à la main. C'est elle qui
        débloque « Récupérer le résultat dans Edge » : avant, Milo refuse
        de lire Edge, pour ne jamais valider une ancienne réponse."""
        project = self.get(pid)
        if not project:
            raise ValueError("Projet Milo introuvable.")
        task = self._find_task(project, task_id)
        if task.get("channel") != "page":
            raise ValueError("Cette tâche est en canal API.")
        self._check_edge_task_ready(project, task, "envoyer", edge=False)
        if str(task.get("status", "")).startswith("terminée"):
            raise ValueError("Cette tâche est déjà terminée.")
        task["manual_status"] = "envoyée, en attente du résultat"
        task["status"] = "envoyée, en attente du résultat"
        task["edge_sent_confirmed_at"] = time.time()
        if not task.get("edge_prompt_hash"):
            prompt = task.get("prompt") or self._task_prompt(project, task)
            task["edge_prompt_hash"] = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        project["status"] = "en attente d'envoi manuel"
        self._save(project)
        return project

    def submit_task_result(self, pid, task_id, result="", filename="", data_url=""):
        """Résultat rapporté par Maxence (collé ou fichier importé) : tâche
        terminée, assemblage final mis à jour. Aucune lecture du compte."""
        project = self.get(pid)
        if not project:
            raise ValueError("Projet Milo introuvable.")
        task = self._find_task(project, task_id)
        result = str(result or "").strip()
        saved = ""
        if data_url:
            saved = self._save_imported_file(project, filename or "resultat-importe", data_url)
            if not result:
                result = f"Fichier importé depuis la page IA : {saved}"
        if len(result) < 1:
            raise ValueError("Collez le résultat de l'IA (texte ou code), ou importez un fichier.")
        if len(result) > RESULT_MAX_CHARS:
            raise ValueError(
                f"Réponse trop longue ({len(result)} caractères, maximum "
                f"{RESULT_MAX_CHARS}) : elle serait coupée, donc Milo ne la "
                "valide pas comme complète. Demande à l'IA une version plus "
                "courte ou en plusieurs morceaux, puis réessaie.")
        task["result"] = result
        task["status"] = "terminée"
        task["completed_at"] = time.time()  # la plus récente gagne à l'assemblage
        task["manual_status"] = "résultat reçu"
        task["cost_usd"] = 0.0
        task["error"] = ""
        task.setdefault("attempts", []).append(
            {"model": task.get("model") or "page web (envoi manuel)", "tier": 0,
             "ok": True, "cost_usd": 0.0, "manual": True, "file": saved})
        self._journal({"kind": "attempt", "project": pid, "task": task_id,
                       "type": task["type"], "difficulty": task.get("difficulty", "moyenne"),
                       "provider": task.get("provider", ""), "model": task.get("model", ""),
                       "tier": 0, "cost_usd": 0.0, "ok": True, "manual": True})
        self._save(project)  # écrit les fichiers de la tâche avant l'assemblage
        self._assemble(project)
        statuses = [t["status"] for t in project["tasks"]]
        if all(st.startswith("terminée") for st in statuses):
            project["status"] = "terminé"
        elif any(t.get("channel") == "page" and not t["status"].startswith("terminée")
                 for t in project["tasks"]):
            project["status"] = "en attente d'envoi manuel"
        else:
            project["status"] = "en pause"
        self._save(project)
        # Tâches dépendantes devenues prêtes : on relance le moteur (les
        # tâches Page Edge attendront leur clic, les API gratuites partent).
        done = {t["id"] for t in project["tasks"] if t["status"].startswith("terminée")}
        if any(t.get("channel") != "page" and t["status"] in ("à faire", "échec")
               and task_id in t["depends_on"]
               and all(d in done for d in t["depends_on"]) for t in project["tasks"]):
            self.run_async(pid)
        return project

    def delete_task_result(self, pid, task_id):
        """« Supprimer ce résultat et recommencer » : efface le résultat
        d'une tâche (ex. fragment ChatGPT pas bon), la remet en
        « à envoyer », réassemble le résultat final sans ce morceau.
        Relance propre ensuite via Edge ou copier/coller."""
        project = self.get(pid)
        if not project:
            raise ValueError("Projet Milo introuvable.")
        task = self._find_task(project, task_id)
        if not (task.get("result") or "").strip():
            raise ValueError("Cette tâche n'a pas encore de résultat à supprimer.")
        task["result"] = ""
        task["completed_at"] = None
        task["error"] = ""
        task["feedback"] = ""
        task["edge_tab_id"] = None
        task["edge_tab_url"] = ""
        task["edge_profile_id"] = ""
        task["edge_sent_confirmed_at"] = None
        task["edge_filled_at"] = None
        task["edge_prompt_hash"] = ""
        if task.get("channel") == "page":
            task["status"] = "à envoyer"
            task["manual_status"] = "à envoyer"
            project["status"] = "en attente d'envoi manuel"
        else:
            task["status"] = "à faire"
            task["manual_status"] = ""
            project["status"] = "en pause"
        self._save(project)
        self._assemble(project)
        if not self._done_tasks(project):
            ws = self._workspace(pid)
            for name in ("resultat/index.html", "resultat/resultat.md"):
                stale = ws / name
                if stale.is_file():
                    stale.unlink()
        self._save(project)
        return project

    def _local_repair(self, page, problems, complete=None):
        """Réparation locale d'abord (1.9.10, demande de Maxence : Milo
        répare tout seul, sans redonner le code aux IA externes).
        1) règles (fautes de frappe évidentes, 0 token) ;
        2) modèle local Ollama seulement (gratuit, jamais Claude/GPT/
           Gemini/Qwen externes, pause respectée), boucle bornée à
           2 tentatives au total, re-validation après chaque essai.
        Renvoie (page, corrections, problèmes restants)."""
        fixes = []
        page, rule_fixes = repair_html_by_rules(page)
        fixes += rule_fixes
        problems = validate_html_page(page)
        attempts = 1 if rule_fixes else 0
        while problems and attempts < 2:
            attempts += 1
            model = ""
            if "ollama" not in self.paused_providers():
                try:
                    for ref in self.brain.available():
                        if ref.startswith("ollama:"):
                            model = ref
                            break
                except Exception:
                    model = ""
            if not model:
                break
            prompt = ("Corrige ce code HTML pour qu'il se lance dans l'aperçu. "
                      "Erreurs détectées par Milo : " + "; ".join(problems)
                      + ". Réponds uniquement par la page HTML complète corrigée "
                        "(<!DOCTYPE html>…</html>), CSS et JavaScript intégrés, "
                        "aucune ressource réseau hors cdnjs/jsDelivr/unpkg.\n\n"
                        f"Code à corriger :\n{page}")
            try:
                if complete is not None:
                    out = complete(model, "Tu corriges du code HTML/JS cassé.",
                                   [{"role": "user", "content": prompt}],
                                   max_tokens=8000)
                else:
                    out = self.brain.complete(
                        model, "Tu corriges du code HTML/JS cassé.",
                        [{"role": "user", "content": prompt}],
                        max_tokens=8000, temperature=0.2)
                text = out[0] if isinstance(out, tuple) else out
            except Exception:
                break
            docs = extract_html_documents(text or "")
            if not docs:
                break
            candidate_problems = validate_html_page(docs[0])
            if len(candidate_problems) >= len(problems):
                break  # pas mieux : on garde la version d'origine
            page, problems = docs[0], candidate_problems
            fixes.append(f"correction par le modèle local ({model.split(':', 1)[1]})")
        return page, fixes, problems

    def repair_final(self, pid):
        """« Réparer » (1.9.10) : Milo répare d'abord TOUT SEUL en local
        (règles + modèle local Ollama, 0 token externe), comme demandé
        par Maxence. Seulement si la réparation locale échoue, on renvoie
        le code à l'IA code (même IA, même canal Edge/API) dans une
        nouvelle tâche de correction. L'ancien résultat reste consultable."""
        project = self.get(pid)
        if not project:
            raise ValueError("Projet Milo introuvable.")
        final = dict(project.get("final") or {})
        base = next((t for t in project["tasks"]
                     if t["id"] == final.get("repair_task_id")), None)
        if base is None:
            cands = self._html_candidates(project)
            base = cands[0][1] if cands else None
        # Re-validation avec les contrôles actuels (un ancien final peut
        # ne pas signaler une faute type RYON détectée depuis).
        ws = self._workspace(pid)
        final_file = ws / "resultat" / "index.html"
        page = ""
        if final_file.is_file():
            page = final_file.read_text(encoding="utf-8", errors="replace")
        if not page and base is not None:
            docs0 = extract_html_documents(base.get("result") or "")
            page = docs0[0] if docs0 else ""
        broken = validate_html_page(page) if page else (final.get("broken_html") or [])
        if not broken:
            raise ValueError("Rien à réparer : la page finale n'est pas signalée cassée.")
        if page:
            fixed, fixes, remaining = self._local_repair(page, broken)
            if fixes and not remaining:
                final_file.parent.mkdir(parents=True, exist_ok=True)
                final_file.write_text(fixed, encoding="utf-8")
                final.update({
                    "status": "assemblé", "broken_html": [],
                    "local_repairs": fixes, "repair_task_id": "",
                    "message": ("Milo a réparé tout seul, en local, sans "
                                "redonner le code aux IA : "
                                + ", ".join(fixes)
                                + ". Le résultat final est mis à jour à "
                                  "droite, relance l'aperçu pour jouer.")})
                project["final"] = final
                self._save(project)
                return project
            if fixes:
                # Mieux mais pas parfait : on garde la version améliorée.
                final_file.parent.mkdir(parents=True, exist_ok=True)
                final_file.write_text(fixed, encoding="utf-8")
                page, broken = fixed, remaining
                final["local_repairs"] = fixes
        if not base:
            raise ValueError("Milo a essayé de réparer tout seul, ça n'a pas "
                             "suffi, et aucune tâche code à relancer.")
        docs = extract_html_documents(base.get("result") or "")
        code = page or (docs[0] if docs else (base.get("result") or ""))
        task = dict(base)
        task.update({
            "id": f"repair-{uuid.uuid4().hex[:6]}", "type": "code",
            "title": "Réparation du code (page finale cassée)",
            "brief": ("Milo a essayé de réparer tout seul en local, ça n'a pas suffi. "
                      "Corrige ce code HTML pour qu'il se lance dans l'aperçu : "
                      + "; ".join(broken)
                      + ". Réponds uniquement par la page HTML complète corrigée "
                        "(<!DOCTYPE html>…</html>), CSS et JavaScript intégrés, "
                        "aucune ressource réseau hors cdnjs/jsDelivr/unpkg.\n\n"
                        f"Code à corriger :\n{code}"),
            "depends_on": [], "result": "", "completed_at": None,
            "error": "", "feedback": "",
            "attempts": [], "cost_usd": 0.0,
            "edge_tab_id": None, "edge_tab_url": "", "edge_profile_id": "",
            "why": f"Réparation → {PROVIDER_LABELS.get(base['provider'], base['provider'])} : "
                   "renvoi du code cassé à l'IA code pour correction."})
        if task.get("channel") == "page":
            task["status"] = task["manual_status"] = "à envoyer"
            project["status"] = "en attente d'envoi manuel"
        else:
            task["status"] = "à faire"
            task["manual_status"] = ""
            project["status"] = "planifié"
        task["prompt"] = self._task_prompt(project, task)
        project["tasks"] = list(project["tasks"]) + [task]
        self._save(project)
        return project

    # -------------------------------------------------- connecteur Edge (1.9.4)
    # Extension Microsoft Edge « Milo » (web/extension/) installée par
    # Maxence dans son Edge habituel, déjà connecté à Gemini, ChatGPT,
    # Claude et Qwen. Pont local uniquement : l'extension interroge Milo
    # sur 127.0.0.1 avec un jeton d'appairage. Semi-automatique strict :
    # Milo remplit le prompt préparé dans l'onglet de l'IA, Maxence clique
    # lui-même « Envoyer » dans la page ; la récupération de la dernière
    # réponse visible ne se fait que sur son clic « Récupérer le résultat dans Edge ».
    # Aucun cookie, aucun mot de passe, aucun autre onglet lu, aucun envoi
    # automatique, rien en arrière-plan sans commande explicite.
    EDGE_SITES = {
        "anthropic": ("claude.ai", "Claude"),
        "openai": ("chatgpt.com", "ChatGPT"),
        "gemini": ("gemini.google.com", "Gemini"),
        "qwen": ("chat.qwen.ai", "Qwen"),
    }

    def is_busy(self):
        """Un travail est en cours (projet, commande Edge en attente) :
        le watchdog ne doit pas arrêter Milo fenêtre fermée."""
        with self._edge_cond:
            if self._edge_queue or self._edge_pending:
                return True
        return bool(self._running)

    def edge_token(self, create=False, regenerate=False):
        """Jeton d'appairage de l'extension Edge, dans le coffre de clés
        (chiffré DPAPI sous Windows). Affiché une seule fois à la génération."""
        token = self.keys.get("milo_edge_token")
        if regenerate or (create and not token):
            token = secrets.token_urlsafe(24)
            self.keys.set("milo_edge_token", token)
        return token

    def check_edge_token(self, presented):
        token = self.edge_token()
        return bool(token) and bool(presented) and secrets.compare_digest(str(presented), token)

    def edge_status(self):
        with self._edge_cond:
            connected = self._edge_waiting > 0 or (time.time() - self._edge_last_seen) < 25
            last_seen = self._edge_last_seen
        has_token = bool(self.edge_token())
        state = "connecte" if connected else ("non_appaire" if has_token else "non_installe")
        labels = {"connecte": "Connecteur Edge connecté",
                  "non_appaire": "Connecteur Edge non appairé (ou Edge fermé)",
                  "non_installe": "Connecteur Edge non installé"}
        profiles = self._edge_profile_view()
        if profiles and any(p["connected"] for p in profiles):
            connected = True
            state = "connecte"
        return {"state": state, "label": labels[state], "connected": connected,
                "has_token": has_token, "last_seen": last_seen or None,
                "profiles": profiles,
                "use_pages_in_free_mode": self.edge_pages_setting(),
                "pages_active": self.edge_pages_setting() and connected,
                "extension_folder": str(Path(__file__).resolve().parent.parent / "web" / "extension"),
                "note": "L'extension Milo dans votre Microsoft Edge fait le pont avec vos "
                        "IA déjà connectées : Milo remplit le prompt préparé, vous cliquez "
                        "vous-même Envoyer dans la page de l'IA, puis Milo récupère la "
                        "réponse quand vous cliquez « Récupérer le résultat dans Edge ». Aucun mot "
                        "de passe ni cookie pris, aucun envoi automatique."}

    def _register_edge_profile(self, profile_id, profile_label="", waiting_delta=0):
        pid = self._clean_profile_id(profile_id)
        if not pid:
            return ""
        prof = self._edge_profiles.setdefault(
            pid, {"label": "", "last_seen": 0.0, "waiting": 0})
        label = str(profile_label or "").strip()[:60]
        if label:
            prof["label"] = label
        prof["last_seen"] = time.time()
        prof["waiting"] = max(0, prof.get("waiting", 0) + waiting_delta)
        return pid

    def edge_poll(self, wait=20, profile_id="", profile_label=""):
        """Longue attente de l'extension d'UN profil Edge.

        Ne renvoie qu'une commande adressée exactement à ce profil :
        une commande pour le compte principal ne part jamais dans le
        profil du secondaire, ni l'inverse, et un poll sans identité de
        profil ne reçoit rien. Marque ce profil comme connecté."""
        wait = max(0.0, min(25.0, float(wait or 0)))
        deadline = time.time() + wait
        with self._edge_cond:
            self._edge_last_seen = time.time()
            self._edge_waiting += 1
            pid = self._register_edge_profile(profile_id, profile_label, waiting_delta=1)
            try:
                while True:
                    now = time.time()
                    self._edge_queue = [c for c in self._edge_queue if c["expires"] > now]
                    for i, command in enumerate(self._edge_queue):
                        target = command.get("target_profile_id") or ""
                        if target and pid and target == pid:
                            return self._edge_queue.pop(i)
                    left = deadline - now
                    if left <= 0:
                        return None
                    self._edge_cond.wait(min(left, 5))
                    self._edge_last_seen = time.time()
                    if pid:
                        self._register_edge_profile(pid, profile_label)
            finally:
                self._edge_waiting -= 1
                self._edge_last_seen = time.time()
                if pid:
                    self._register_edge_profile(pid, profile_label, waiting_delta=-1)

    def edge_result(self, command_id, payload):
        payload = payload if isinstance(payload, dict) else {}
        with self._edge_cond:
            pending = self._edge_pending.get(str(command_id))
        if pending is None:
            # Réponse à une commande inconnue/expirée : ignorée, elle ne
            # peut valider aucune tâche.
            return {"ok": False, "message": "Commande Edge inconnue ou expirée : réponse ignorée."}
        got_profile = self._clean_profile_id(payload.get("profile_id"))
        if got_profile != (pending.get("target_profile_id") or ""):
            payload = {"ok": False,
                       "message": "Réponse reçue depuis un autre profil Edge que celui du "
                                  "compte demandé : Milo ne l'utilise pas. Vérifie que le bon "
                                  "profil Edge est ouvert, puis réessaie.",
                       "profile_id": got_profile,
                       "profile_label": str(payload.get("profile_label") or "")[:60]}
        raw_result = str(payload.get("result") or "")
        result = {"ok": bool(payload.get("ok")),
                  "message": str(payload.get("message") or "")[:500],
                  "result": raw_result,
                  "result_chars": max(len(raw_result),
                                      int(payload.get("result_chars") or 0)
                                      if str(payload.get("result_chars") or "").isdigit() else 0),
                  "truncated": bool(payload.get("truncated"))
                  or len(raw_result) > RESULT_MAX_CHARS,
                  "tab_url": str(payload.get("tab_url") or "")[:500],
                  "tab_id": payload.get("tab_id") if isinstance(payload.get("tab_id"), int) else None,
                  "profile_id": self._clean_profile_id(payload.get("profile_id")),
                  "profile_label": str(payload.get("profile_label") or "")[:60]}
        with self._edge_cond:
            self._edge_last_seen = time.time()
            self._register_edge_profile(result["profile_id"], result["profile_label"])
            self._edge_results[str(command_id)] = result
            self._edge_cond.notify_all()
        return {"ok": True}

    def _edge_command(self, action, pid, task_id, timeout=35, account_id=""):
        project = self.get(pid)
        if not project:
            raise ValueError("Projet Milo introuvable.")
        task = self._find_task(project, task_id)
        if task.get("channel") != "page":
            raise ValueError("Cette tâche est en canal API : basculez-la en page IA d'abord.")
        provider = task.get("provider") or ""
        if provider not in self.EDGE_SITES:
            raise ValueError("Le connecteur Edge connaît Gemini, ChatGPT, Claude et Qwen ; "
                             "pour cette IA, utilisez le copier/coller.")
        # Pause et dépendances revérifiées au moment du clic Envoyer /
        # Récupérer, avant même de regarder le jeton ou la file Edge :
        # aucune commande n'est créée si la tâche n'est pas prête.
        self._check_edge_task_ready(project, task,
                                    "récupérer" if action == "fetch" else "envoyer")
        if not self.edge_token():
            raise ValueError("Connecteur Edge non installé : installez l'extension Milo dans "
                             "Edge et appairez-la depuis Pages IA, ou utilisez le copier/coller.")
        # Récupération interdite avant l'envoi manuel confirmé : sans le
        # clic « J'ai cliqué Envoyer dans Edge » de Maxence, Milo ne lit
        # même pas Edge, pour ne jamais valider une ancienne réponse.
        if action == "fetch" and not task.get("edge_sent_confirmed_at"):
            raise ValueError(
                "Pas encore envoyé : Milo ne récupère rien avant ton envoi manuel, "
                "sinon il risquerait de valider une ancienne réponse. Clique d'abord "
                "« Envoyer dans Edge », envoie toi-même le prompt dans la page de l'IA, "
                "puis clique « J'ai cliqué Envoyer dans Edge » dans Milo, et seulement "
                "ensuite « Récupérer le résultat dans Edge ».")
        # Compte choisi par Maxence (défaut : principal). Pour récupérer, on
        # relit le profil où le prompt a été rempli, jamais un autre compte.
        if action == "fetch" and task.get("edge_profile_id"):
            account = self._resolve_account(provider, task.get("account_id") or "")
            target_profile = task["edge_profile_id"]
            if account_id and account and account_id != account["id"]:
                raise ValueError(f"Le résultat est dans le profil Edge de « {task.get('account_label') or account['label']} » : "
                                 "clique « Récupérer le résultat dans Edge » sans changer de compte, "
                                 "ou colle la réponse toi-même dans Milo.")
        else:
            account = self._resolve_account(provider, account_id or task.get("account_id") or "")
            target_profile = self._resolve_target_profile(provider, account)
        if not target_profile:
            raise ValueError("Connecteur Edge non appairé ou Edge fermé : ouvrez Edge, vérifiez "
                             "l'extension Milo (jeton collé), ou utilisez le copier/coller.")
        if account and not account["is_default"] and not target_profile:
            raise ValueError(f"« {account['label']} » n'est pas encore relié à un profil Edge : "
                             "ouvre ce profil Edge avec l'extension Milo appairée, puis dans Milo "
                             "Navigateur → Pages IA, relie ce compte à ce profil. "
                             "Ou choisis le compte principal, ou utilise le copier/coller.")
        profiles = {p["id"]: p for p in self._edge_profile_view()}
        if target_profile and not (profiles.get(target_profile) or {}).get("connected"):
            raise ValueError(f"Profil Edge de « {account['label'] if account else 'ce compte'} » fermé ou extension absente : "
                             "ouvre ce profil Edge (icône profil en haut d'Edge), vérifie l'extension "
                             "Milo appairée dans ce profil, puis réessaie. Ou choisis l'autre compte, "
                             "ou utilise le copier/coller.")
        prep = self.prepare_task(pid, task_id, fetch=(action == "fetch"))
        command = {"id": uuid.uuid4().hex, "action": action, "provider": provider,
                   "label": self.EDGE_SITES[provider][1], "host": self.EDGE_SITES[provider][0],
                   "page_url": prep["page_url"], "project_id": pid, "task_id": task_id,
                   "prompt": prep["prompt"],
                   "tab_url": task.get("edge_tab_url", ""), "tab_id": task.get("edge_tab_id"),
                   "account_id": account["id"] if account else "",
                   "account_label": account["label"] if account else "",
                   "target_profile_id": target_profile,
                   "expires": time.time() + timeout}
        with self._edge_cond:
            self._edge_pending[command["id"]] = {
                "target_profile_id": target_profile,
                "account_id": command["account_id"], "action": action}
            self._edge_queue.append(command)
            self._edge_cond.notify_all()
            deadline = time.time() + timeout
            try:
                while command["id"] not in self._edge_results:
                    left = deadline - time.time()
                    if left <= 0:
                        self._edge_queue = [c for c in self._edge_queue if c["id"] != command["id"]]
                        raise ValueError("L'extension Edge n'a pas répondu à temps : vérifiez que le bon "
                                         "profil Edge est ouvert avec l'onglet de l'IA (mauvais profil ?), "
                                         "ou utilisez le copier/coller.")
                    self._edge_cond.wait(min(left, 5))
                out = self._edge_results.pop(command["id"])
            finally:
                self._edge_pending.pop(command["id"], None)
        # Ceinture et bretelles : la réponse doit venir du profil visé.
        if out.get("profile_id") and out["profile_id"] != target_profile:
            raise ValueError("Réponse reçue depuis un autre profil Edge que celui du compte "
                             "demandé : Milo ne l'utilise pas. Vérifie le profil Edge ouvert, "
                             "puis réessaie.")
        out["target_profile_id"] = target_profile
        return out, prep, account

    def edge_send_task(self, pid, task_id, account_id=""):
        """« Envoyer dans Edge » : remplit le prompt dans l'onglet de l'IA.
        Maxence clique lui-même Envoyer dans la page : rien n'est envoyé ici.
        L'onglet rempli est mémorisé pour relire exactement le même."""
        out, prep, account = self._edge_command("fill", pid, task_id, account_id=account_id)
        if not out["ok"]:
            raise ValueError(out["message"] or "L'extension Edge n'a pas pu remplir le prompt : "
                             "utilisez « Copier le prompt » en secours.")
        project = self.get(pid)
        task = self._find_task(project, task_id)
        task["manual_status"] = "en attente de ton clic Envoyer dans Edge"
        task["status"] = "en attente de ton clic Envoyer dans Edge"
        # Rempli n'est pas envoyé : toute ancienne confirmation tombe,
        # la récupération restera bloquée jusqu'au nouvel envoi manuel.
        task["edge_sent_confirmed_at"] = None
        task["edge_filled_at"] = time.time()
        task["edge_prompt_hash"] = hashlib.sha256(prep["prompt"].encode("utf-8")).hexdigest()
        task["edge_tab_url"] = out.get("tab_url") or task.get("edge_tab_url", "")
        task["edge_tab_id"] = out.get("tab_id")
        if account:
            task["account_id"] = account["id"]
            task["account_label"] = account["label"]
        task["edge_profile_id"] = out.get("target_profile_id") or out.get("profile_id") or ""
        task["edge_profile_label"] = out.get("profile_label") or ""
        task["error"] = ""
        project["status"] = "en attente d'envoi manuel"
        self._save(project)
        return {"project_id": pid, "task_id": task_id, "page_url": prep["page_url"],
                "prompt": prep["prompt"], "manual_status": task["manual_status"],
                "account_id": task.get("account_id", ""),
                "account_label": task.get("account_label", ""),
                "message": "Prompt rempli dans Edge (" + (task.get("account_label") or prep["label"]) + ") : "
                           "en attente de ton clic Envoyer dans Edge. Relis-le, cliquez vous-même Envoyer "
                           "dans la page de l'IA, puis reviens dans Milo et clique "
                           "« J'ai cliqué Envoyer dans Edge » : seulement après, Milo pourra "
                           "récupérer le résultat."}

    def edge_fetch_task(self, pid, task_id, account_id=""):
        """« Récupérer le résultat dans Edge » : lit la dernière réponse visible dans
        l'onglet mémorisé de l'IA, sur clic explicite, puis tâche terminée,
        assemblage mis à jour et tâches dépendantes relancées."""
        out, prep, account = self._edge_command("fetch", pid, task_id, account_id=account_id)
        result = (out.get("result") or "").strip()
        # Fragment trop court (ex. 278 caractères lus chez ChatGPT au lieu
        # de la proposition complète) : on refuse plutôt que terminer la
        # tâche avec un bout. Une vraie réponse courte peut toujours être
        # collée à la main dans Milo.
        # Jamais valider le prompt lui-même ni un bout du prompt renvoyé
        # par un repli de lecture : ce n'est pas une réponse de l'IA.
        norm = lambda t: re.sub(r"\s+", " ", (t or "")).strip().lower()
        prompt_norm, result_norm = norm(prep["prompt"]), norm(result)
        prompt_echo = bool(out["ok"]) and bool(result_norm) and result_norm in prompt_norm
        fragment = bool(out["ok"]) and 0 < len(result) < 350
        too_long = bool(out["ok"]) and (out.get("truncated")
                                        or len(result) > RESULT_MAX_CHARS)
        if not out["ok"] or not result or fragment or too_long or prompt_echo:
            project = self.get(pid)
            task = self._find_task(project, task_id)
            # L'envoi manuel reste confirmé : on peut réessayer la lecture
            # quand la réponse sera prête, sans repasser par l'envoi.
            task["manual_status"] = "clique Récupérer le résultat"
            task["status"] = "clique Récupérer le résultat"
            message = out["message"] or ""
            if too_long:
                message = (f"Réponse trop longue, coupée : l'IA a écrit plus de "
                           f"{RESULT_MAX_CHARS} caractères dans Edge, Milo ne la "
                           "valide pas comme complète. Demande à l'IA une version "
                           "plus courte ou en plusieurs morceaux, puis clique à "
                           "nouveau « Récupérer le résultat dans Edge », ou colle "
                           "la réponse toi-même dans Milo.")
            elif prompt_echo:
                message = ("Ce que Milo a lu dans Edge, c'est le prompt (ou un bout du prompt), "
                           "pas une réponse de l'IA : rien n'est validé. Vérifie que tu as bien "
                           "cliqué Envoyer dans la page de l'IA et que sa réponse est affichée, "
                           "puis clique à nouveau « Récupérer le résultat dans Edge », ou colle "
                           "la réponse toi-même dans Milo.")
            elif fragment:
                message = (f"Réponse pas encore prête ou fragment trop court "
                           f"({len(result)} caractères lus dans Edge) : attends la fin "
                           "de la réponse de l'IA, puis clique à nouveau "
                           "« Récupérer le résultat dans Edge ». Si la vraie réponse "
                           "est courte, colle-la toi-même dans Milo.")
            task["error"] = message
            self._save(project)
            raise ValueError(message or "Réponse pas encore prête dans Edge : attends la "
                             "fin de la réponse, puis réessaie, ou colle-la toi-même dans Milo.")
        project = self.submit_task_result(pid, task_id, out["result"])
        label = (account or {}).get("label") or prep["label"]
        return {"project": project, "message": f"Résultat récupéré depuis Edge ({label}) : "
                "tâche terminée, assemblage mis à jour."}

    def _save_imported_file(self, project, filename, data_url):
        m = re.match(r"data:([^;,]+)?(;base64)?,(.*)$", str(data_url or ""), re.S)
        if not m:
            raise ValueError("Fichier illisible.")
        try:
            data = base64.b64decode(m.group(3), validate=False) if m.group(2) else m.group(3).encode()
        except Exception:
            raise ValueError("Fichier illisible.") from None
        if len(data) > 20 * 1024 * 1024:
            raise ValueError("Fichier trop lourd (20 Mo maximum).")
        name = re.sub(r"[^\w.\- ]+", "-", Path(str(filename or "fichier")).name).strip() or "fichier"
        ws = self._workspace(project["id"]) / "imports"
        ws.mkdir(parents=True, exist_ok=True)
        target = ws / name
        n = 1
        while target.exists() and target.read_bytes() != data:
            n += 1
            target = ws / f"{Path(name).stem}-{n}{Path(name).suffix}"
        target.write_bytes(data)
        return f"imports/{target.name}"

    # -------------------------------------------------- import d'un projet commencé
    # Maxence a des projets Claude commencés et pas assez de tokens Claude pour
    # les finir : il apporte le projet à Milo (coller, fichier, ZIP, GitHub),
    # Milo analyse localement, résume l'état, propose les prochaines tâches,
    # les répartit selon les points forts, puis assemble le résultat final.
    # Aucune lecture automatique du compte Claude.
    _IMPORT_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}

    # Limites d'import : au-delà, Milo REFUSE tout l'import en le disant,
    # au lieu d'importer un bout du projet en silence.
    _IMPORT_MAX_FILES = 2000
    _IMPORT_MAX_FILE_BYTES = 10 * 1024 * 1024
    _IMPORT_MAX_TOTAL_BYTES = 50 * 1024 * 1024
    # Contexte projet transmis aux IA : assez large pour continuer du
    # vrai code, avec coupures annoncées dans le contexte lui-même.
    _IMPORT_CONTEXT_CHARS = 30000
    _IMPORT_CONTEXT_PER_FILE = 12000

    def _safe_relpath(self, name):
        parts = [p for p in str(name or "").replace("\\", "/").split("/")
                 if p not in ("", ".", "..")]
        if not parts or any(p in self._IMPORT_SKIP_DIRS for p in parts):
            return None
        clean = [re.sub(r"[^\w.\- ]+", "-", p).strip() or "fichier" for p in parts]
        # Profondeur conservée entière : tronquer le chemin faisait que
        # deux fichiers profonds différents s'écrasaient l'un l'autre.
        return "/".join(clean)

    def _zip_files(self, data):
        """Lit un ZIP sans rien tronquer ni écraser en silence.

        Renvoie (fichiers, avertissements en français simple). Trop de
        fichiers / fichier trop gros / total trop gros / fichier illisible
        dans le ZIP = refus de tout l'import, avec l'explication. Dossiers
        ignorés volontairement (node_modules, .git…) et fichiers renommés
        pour éviter un écrasement = avertissements explicites.
        """
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise ValueError("Ce fichier ZIP est illisible.") from None
        infos = [i for i in zf.infolist() if not i.is_dir()]
        # Dossier racine unique (export GitHub) : on l'enlève.
        roots = {i.filename.replace("\\", "/").split("/")[0] for i in infos}
        root = list(roots)[0] if len(roots) == 1 else ""
        strip = (root + "/") if root and len(infos) > 1 and all(
            i.filename.replace("\\", "/").startswith(root + "/") for i in infos) else ""
        files, warnings, skipped, seen = [], [], [], {}
        total = 0
        for info in infos:
            name = info.filename.replace("\\", "/")
            if strip and name.startswith(strip):
                name = name[len(strip):]
            parts = [x for x in name.split("/") if x not in ("", ".")]
            if any(x in self._IMPORT_SKIP_DIRS for x in parts):
                skipped.append(name)
                continue
            rel = self._safe_relpath(name)
            if not rel:
                skipped.append(name)
                continue
            if len(rel) > 240:
                raise ValueError(
                    f"Chemin trop long dans le ZIP : « {name[:120]} ». Milo n'a rien "
                    "importé, pour ne pas risquer un fichier coupé ou écrasé. "
                    "Raccourcis les noms de dossiers, puis réessaie.")
            if info.file_size > self._IMPORT_MAX_FILE_BYTES:
                raise ValueError(
                    f"Fichier trop gros dans le ZIP : « {name} » fait "
                    f"{info.file_size // (1024 * 1024)} Mo (maximum "
                    f"{self._IMPORT_MAX_FILE_BYTES // (1024 * 1024)} Mo par fichier). "
                    "Milo n'a rien importé plutôt que d'importer un projet incomplet "
                    "sans le dire. Retire ou réduis ce fichier, puis réessaie.")
            total += info.file_size
            if total > self._IMPORT_MAX_TOTAL_BYTES:
                raise ValueError(
                    "ZIP trop gros une fois décompressé (plus de "
                    f"{self._IMPORT_MAX_TOTAL_BYTES // (1024 * 1024)} Mo). Milo n'a rien "
                    "importé plutôt que d'en prendre seulement un bout sans le dire. "
                    "Retire les gros fichiers ou découpe le projet, puis réessaie.")
            if len(files) >= self._IMPORT_MAX_FILES:
                raise ValueError(
                    f"Trop de fichiers dans le ZIP (plus de {self._IMPORT_MAX_FILES}). "
                    "Milo n'a rien importé plutôt que d'en oublier une partie sans le "
                    "dire. Retire les dossiers inutiles (node_modules est déjà ignoré), "
                    "puis réessaie.")
            try:
                content = zf.read(info)
            except Exception:
                raise ValueError(
                    f"Fichier illisible dans le ZIP : « {name} ». Milo n'a rien "
                    "importé plutôt que de continuer sans ce fichier sans le dire. "
                    "Refais le ZIP, puis réessaie.") from None
            if rel != name:
                warnings.append(f"Chemin simplifié pour la sécurité : « {name} » "
                                f"est devenu « {rel} ».")
            # Écrasement interdit : doublon exact, nom nettoyé identique ou
            # même nom à la casse près (Windows) -> renommé, et signalé.
            key = rel.lower()
            if key in seen:
                stem, suffix = Path(rel).stem, Path(rel).suffix
                parent = str(Path(rel).parent)
                n = 2
                while True:
                    cand = f"{stem}-{n}{suffix}"
                    cand = cand if parent in (".", "") else f"{parent}/{cand}"
                    if cand.lower() not in seen:
                        break
                    n += 1
                warnings.append(
                    f"Deux fichiers auraient eu le même nom « {rel} » : le deuxième "
                    f"(« {name} ») est gardé sous le nom « {cand} », rien n'est écrasé.")
                rel, key = cand, cand.lower()
            seen[key] = rel
            files.append((rel, content))
        if skipped:
            examples = ", ".join(f"« {x} »" for x in skipped[:3])
            warnings.append(
                f"{len(skipped)} fichier(s) ignoré(s) volontairement (dossiers "
                f"node_modules, .git, dist… ou chemin inutilisable), par exemple "
                f"{examples}. Le reste du projet est importé en entier.")
        if not files:
            raise ValueError("Aucun fichier utilisable dans ce ZIP.")
        paths = {rel.lower() for rel, _ in files}
        for rel, _ in files:
            parts = rel.lower().split("/")
            for i in range(1, len(parts)):
                if "/".join(parts[:i]) in paths:
                    raise ValueError(
                        f"ZIP incohérent : « {'/'.join(parts[:i])} » est à la fois un "
                        "fichier et un dossier. Milo n'a rien importé, pour ne pas "
                        "laisser un projet à moitié écrit. Renomme l'un des deux, "
                        "puis réessaie.")
        return files, warnings

    def _github_files(self, url):
        u = urlparse(str(url or "").strip())
        parts = [p for p in u.path.split("/") if p]
        if u.scheme != "https" or u.netloc.lower() != "github.com" or len(parts) < 2:
            raise ValueError("Adresse GitHub attendue : https://github.com/nom-du-compte/nom-du-depot")
        owner, repo = parts[0], parts[1].removesuffix(".git")
        if not re.fullmatch(r"[\w.-]+", owner) or not re.fullmatch(r"[\w.-]+", repo):
            raise ValueError("Adresse GitHub illisible.")
        archive = f"https://codeload.github.com/{quote(owner)}/{quote(repo)}/zip/HEAD"
        req = urllib.request.Request(archive, headers={"User-Agent": "Milo"})
        try:
            with https_opener().open(req, timeout=30) as r:
                data = r.read(25 * 1024 * 1024 + 1)
        except Exception as e:
            raise ValueError(f"Dépôt GitHub inaccessible ({str(e)[:140]}). "
                             "S'il est privé, téléchargez le ZIP depuis GitHub et importez le fichier.") from None
        if len(data) > 25 * 1024 * 1024:
            raise ValueError("Dépôt trop lourd à importer (25 Mo maximum).")
        files, warnings = self._zip_files(data)
        return files, warnings, f"{owner}/{repo}"

    def _analyze_import(self, files, warnings=None):
        """Analyse locale (sans token) : inventaire, état, points à finir,
        et contexte suffisant à transmettre aux IA (fichiers prioritaires
        en entier quand c'est possible, coupures toujours annoncées)."""
        warnings = list(warnings or [])
        exts, todos, entrypoints, texts = {}, [], [], {}
        total_bytes = 0
        for rel, data in files:
            total_bytes += len(data)
            ext = Path(rel).suffix.lower() or "(sans extension)"
            exts[ext] = exts.get(ext, 0) + 1
            if Path(rel).name.lower() in ("index.html", "main.py", "app.py", "main.js",
                                          "app.js", "main.tsx", "readme.md"):
                entrypoints.append(rel)
            if ext in self.TEXT_EXTS:
                text = data.decode("utf-8", errors="replace")
                texts[rel] = text
                for line in text.splitlines():
                    if re.search(r"\b(TODO|FIXME|XXX|à finir|a finir)\b", line, re.I):
                        todos.append(f"{rel} : {line.strip()[:140]}")
        kinds = ", ".join(f"{n} × {e}" for e, n in sorted(exts.items(), key=lambda kv: -kv[1])[:6])
        lines = [f"{len(files)} fichier(s) importé(s), {total_bytes // 1024} Ko au total ({kinds})."]
        if entrypoints:
            shown = ", ".join(entrypoints[:6])
            extra = f" (+{len(entrypoints) - 6} autre(s))" if len(entrypoints) > 6 else ""
            lines.append(f"Points d'entrée repérés : {shown}{extra}.")
        if todos:
            shown = " ; ".join(todos[:6])
            extra = f" (+{len(todos) - 6} autre(s), liste complète dans ETAT-DU-PROJET.md)" \
                if len(todos) > 6 else ""
            lines.append(f"{len(todos)} point(s) marqué(s) à finir : {shown}{extra}.")
        else:
            lines.append("Aucun TODO/FIXME repéré : le projet semble surtout à compléter et à vérifier.")
        if warnings:
            lines.append("À savoir sur l'import : " + " ".join(warnings))
        summary = " ".join(lines)
        # Contexte IA : README et points d'entrée d'abord, puis les autres
        # fichiers texte (les plus petits d'abord pour en couvrir plus).
        def priority(rel):
            name = Path(rel).name.lower()
            if name == "readme.md":
                return (0, len(texts[rel]))
            if rel in entrypoints:
                return (1, len(texts[rel]))
            return (2, len(texts[rel]))
        budget = self._IMPORT_CONTEXT_CHARS
        chunks, omitted, cut = [], [], []
        for rel in sorted(texts, key=priority):
            text = texts[rel].strip()
            if len(text) <= 40:
                continue
            take = min(len(text), self._IMPORT_CONTEXT_PER_FILE, budget)
            if take <= 0:
                omitted.append(rel)
                continue
            chunk = text[:take]
            if take < len(text):
                cut.append(rel)
                chunk += (f"\n[… fichier coupé ici dans le contexte transmis : "
                          f"{take} caractères sur {len(text)}. Le fichier complet est "
                          f"dans import/{rel} sur le PC ; ne devine pas la suite.]")
            chunks.append(f"--- import/{rel} ---\n{chunk}")
            budget -= take
        file_list = [f"- import/{rel} ({len(data)} octets)" for rel, data in files[:200]]
        if len(files) > 200:
            file_list.append(f"- … et {len(files) - 200} autre(s) fichier(s) "
                             "(liste complète dans ETAT-DU-PROJET.md)")
        context_parts = [f"État du projet importé : {summary}",
                         "Fichiers du projet :\n" + "\n".join(file_list)]
        if chunks:
            context_parts.append("Code et textes existants (reprends-les, ne recommence "
                                 "pas de zéro) :\n\n" + "\n\n".join(chunks))
        if omitted:
            context_parts.append(
                "Fichiers texte non joints au contexte (place limitée, ils existent "
                "dans le dossier import/ du projet) : " + ", ".join(omitted[:20])
                + (f" (+{len(omitted) - 20} autre(s))" if len(omitted) > 20 else "")
                + ". Si ta tâche en a besoin, dis-le au lieu de deviner leur contenu.")
        if todos:
            context_parts.append("Points marqués à finir (tous) :\n"
                                 + "\n".join(f"- {t}" for t in todos[:50])
                                 + (f"\n- … et {len(todos) - 50} autre(s)" if len(todos) > 50 else ""))
        return summary, todos, entrypoints, "\n\n".join(context_parts)

    def import_project(self, title="", content="", filename="", data_url="", github_url=""):
        """Importer un projet commencé (Claude ou autre), apporté par Maxence."""
        files, source, warnings = [], "", []
        if github_url:
            files, warnings, repo = self._github_files(github_url)
            source = f"GitHub {repo}"
        elif data_url:
            m = re.match(r"data:([^;,]+)?(;base64)?,(.*)$", str(data_url), re.S)
            if not m:
                raise ValueError("Fichier illisible.")
            try:
                data = base64.b64decode(m.group(3)) if m.group(2) else m.group(3).encode()
            except Exception:
                raise ValueError("Fichier illisible.") from None
            if len(data) > 25 * 1024 * 1024:
                raise ValueError("Fichier trop lourd (25 Mo maximum).")
            name = Path(str(filename or "projet-importe")).name
            if name.lower().endswith(".zip"):
                (files, warnings), source = self._zip_files(data), f"ZIP {name}"
            else:
                rel = self._safe_relpath(name) or "projet-importe.txt"
                files, source = [(rel, data)], f"fichier {name}"
        elif str(content or "").strip():
            text = str(content).strip()
            name = "artefact-claude.html" if extract_html_documents(text) else "projet-colle.md"
            files, source = [(name, text.encode("utf-8"))], "texte/code collé"
        else:
            raise ValueError("Collez le code ou le texte du projet, importez un fichier/ZIP, "
                             "ou donnez l'adresse GitHub du dépôt.")
        summary, todos, entrypoints, context = self._analyze_import(files, warnings)
        title = str(title or "").strip()[:160] or "Projet importé à continuer"
        idea = (f"Continuer et finir ce projet déjà commencé : {title}. "
                "Ne pas repartir de zéro : reprendre le code existant, le compléter, "
                "corriger ce qui manque et livrer le résultat final.")
        project = self.create(idea, source="import")
        project["title"] = title
        project["import_source"] = source
        project["import_summary"] = summary
        project["import_todos"] = todos
        project["import_warnings"] = warnings
        project["import_context"] = context
        project["imported_files"] = [rel for rel, _ in files]
        for t in project["tasks"]:
            # Le contexte complet part dans le prompt via _brief (une
            # seule fois), pas tronqué dans chaque brief.
            t["brief"] = (f"{t['brief']}\n\nProjet importé ({source}) à continuer : "
                          "reprends le code existant joint au contexte, ne recommence "
                          "pas de zéro.")
            t["prompt"] = self._task_prompt(project, t)
        ws = self._workspace(project["id"])
        imp = ws / "import"
        for rel, data in files:
            target = imp / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise ValueError(
                    f"« {rel} » existe déjà dans le dossier d'import : Milo refuse "
                    "d'écraser un fichier en silence. Réimporte dans un nouveau projet.")
            target.write_bytes(data)
        (ws / "ETAT-DU-PROJET.md").write_text(
            f"# État du projet importé — {title}\n\nSource : {source} "
            "(apporté par Maxence ; aucune lecture automatique du compte Claude).\n\n"
            f"{summary}\n\n"
            + ("## À savoir sur l'import\n" + "\n".join(f"- {w}" for w in warnings) + "\n\n"
               if warnings else "")
            + ("## Points à finir\n" + "\n".join(f"- {t}" for t in todos) + "\n\n"
               if todos else "")
            + "## Fichiers\n" + "\n".join(f"- import/{r}" for r, _ in files) +
            "\n\n## Prochaines tâches proposées\n" +
            "\n".join(f"- {t['title']} ({t['type']}) : {t.get('why', '')}" for t in project["tasks"]) + "\n",
            encoding="utf-8")
        # Si le projet importé contient déjà un site, il s'ouvre à droite tout
        # de suite comme état de départ ; l'assemblage le remplacera ensuite.
        html = next(((r, d) for r, d in files if r.lower().endswith((".html", ".htm"))), None)
        if html:
            out = ws / "resultat"
            out.mkdir(exist_ok=True)
            (out / "index.html").write_bytes(html[1])
            project["final"] = {"status": "importé", "kind": "site", "path": "resultat/index.html",
                                "preview_path": "resultat/index.html",
                                "message": "Projet importé : voici son état de départ à droite. "
                                           "Milo propose les prochaines tâches ci-dessous, puis "
                                           "assemblera le résultat final au même endroit.",
                                "sources": [], "assembled_by": "import", "cost_usd": 0.0,
                                "missing": [], "assembled_at": time.time(), "signature": ""}
        project["status"] = "en attente d'envoi manuel" if any(
            t.get("channel") == "page" for t in project["tasks"]) else "planifié"
        self._save(project)
        return project


    # -------------------------------------------------- agents planifiés
    # Comme des tâches planifiées : nom, horaire/fréquence, action préparée,
    # journal des exécutions, pause/suppression. Milo peut ouvrir une page,
    # préparer un prompt, lancer un projet ou rappeler Maxence tout seul.
    # En revanche, une action dans un compte ou un jeu (ouvrir des packs,
    # dépenser une monnaie du jeu, cliquer à sa place) n'est jamais faite en
    # cachette : Milo prépare, ouvre la bonne page et demande confirmation à
    # Maxence avant l'action irréversible — et c'est Maxence qui clique.
    # Si le jeu interdit l'automatisation, il faut respecter ses règles.
    AGENT_ACTIONS = ("open_page", "prepare_prompt", "launch_project", "remind", "game_packs")
    AGENT_SCHEDULES = ("manual", "daily", "weekly", "interval")
    # Une confirmation packs vaut pour UNE demande précise, pendant 1 h :
    # passé ce délai, Milo redemande au lieu d'ouvrir une page surprise.
    AGENT_CONFIRM_TTL = 3600

    def _agents(self):
        return [a for a in (self.settings.get("milo_agents") or []) if isinstance(a, dict)]

    def _save_agents(self, agents):
        self.settings.update({"milo_agents": agents})

    @staticmethod
    def _next_run(schedule, after=None):
        after = after or time.time()
        kind = schedule.get("kind", "manual")
        if kind == "interval":
            return after + max(5, int(schedule.get("interval_minutes") or 60)) * 60
        if kind in ("daily", "weekly"):
            hh, mm = (schedule.get("time") or "09:00").split(":")
            dt = datetime.datetime.fromtimestamp(after).replace(
                hour=int(hh), minute=int(mm), second=0, microsecond=0)
            if kind == "daily":
                if dt.timestamp() <= after:
                    dt += datetime.timedelta(days=1)
            else:
                target = int(schedule.get("weekday") or 0)  # 0 = lundi
                delta = (target - dt.weekday()) % 7
                dt += datetime.timedelta(days=delta)
                if dt.timestamp() <= after:
                    dt += datetime.timedelta(days=7)
            return dt.timestamp()
        return None

    def agents_view(self):
        return {"agents": self._agents(),
                "note": "Milo peut préparer un prompt, lancer un projet ou vous rappeler tout "
                        "seul à l'heure prévue. Pour un jeu (packs WAX par exemple), Milo "
                        "n'ouvre jamais les packs tout seul et ne dépense jamais de diamants : "
                        "à l'heure prévue il demande ta confirmation, et seulement après ton "
                        "clic il ouvre la page du jeu — c'est toi qui cliques dans le jeu. "
                        "Si le jeu interdit l'automatisation, respectez ses règles."}

    def create_agent(self, name, schedule=None, action=None):
        name = str(name or "").strip()[:80]
        if not name:
            raise ValueError("Donnez un nom à cet agent.")
        schedule = schedule or {}
        kind = schedule.get("kind") if schedule.get("kind") in self.AGENT_SCHEDULES else "manual"
        sched = {"kind": kind}
        if kind in ("daily", "weekly"):
            t = str(schedule.get("time") or "09:00")
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
                raise ValueError("Heure attendue au format HH:MM, par exemple 18:30.")
            sched["time"] = t
            if kind == "weekly":
                sched["weekday"] = max(0, min(6, int(schedule.get("weekday") or 0)))
        if kind == "interval":
            sched["interval_minutes"] = max(5, min(10080, int(schedule.get("interval_minutes") or 60)))
        action = action or {}
        atype = action.get("type") if action.get("type") in self.AGENT_ACTIONS else "remind"
        act = {"type": atype,
               "url": str(action.get("url") or "")[:500],
               "prompt": str(action.get("prompt") or "")[:4000],
               "project_idea": str(action.get("project_idea") or "")[:1000],
               "message": str(action.get("message") or "")[:500],
               "irreversible": bool(action.get("irreversible")) or atype == "game_packs"}
        if atype in ("open_page", "game_packs"):
            if not act["url"]:
                raise ValueError(
                    "Il manque l'adresse de la page : pour les packs (WAX ou autre jeu), "
                    "colle l'adresse https de la page des packs, par exemple "
                    "https://le-site-du-jeu.example/packs. Sans adresse, Milo ne saurait "
                    "pas quelle page ouvrir après ta confirmation.")
            u = urlparse(act["url"])
            if u.scheme != "https" or not u.netloc or u.username or u.password:
                raise ValueError("Adresse refusée : il faut une adresse https, sans mot de passe dedans.")
        if atype == "launch_project" and len(act["project_idea"]) < 4:
            raise ValueError("Décrivez le projet que cet agent doit lancer.")
        agent = {"id": uuid.uuid4().hex[:10], "name": name, "enabled": True,
                 "schedule": sched, "action": act, "created": time.time(),
                 "last_run": None, "next_run": self._next_run(sched),
                 "awaiting_confirmation": False, "confirmation_id": "",
                 "confirmation_expires": None, "log": []}
        agents = self._agents()
        agents.append(agent)
        self._save_agents(agents)
        return agent

    def _find_agent(self, agents, agent_id):
        agent = next((a for a in agents if a.get("id") == agent_id), None)
        if not agent:
            raise ValueError("Agent introuvable.")
        return agent

    def set_agent_enabled(self, agent_id, enabled):
        agents = self._agents()
        agent = self._find_agent(agents, agent_id)
        agent["enabled"] = bool(enabled)
        agent["next_run"] = self._next_run(agent["schedule"]) if enabled else None
        if not enabled:
            # Mettre en pause annule la demande de confirmation en cours :
            # elle ne pourra pas ouvrir la page plus tard.
            agent["awaiting_confirmation"] = False
            agent["confirmation_id"] = ""
            agent["confirmation_expires"] = None
        self._save_agents(agents)
        return agent

    def delete_agent(self, agent_id):
        agents = self._agents()
        self._find_agent(agents, agent_id)
        self._save_agents([a for a in agents if a.get("id") != agent_id])
        return {"deleted": True}

    def run_agent(self, agent_id, confirm=False, launch=True, now=None,
                  confirmation_id=""):
        """Exécute un agent (à l'heure prévue ou à la demande).

        Packs / action irréversible dans un compte ou un jeu : JAMAIS
        d'ouverture automatique, jamais de dépense (diamants ou autre).
        À l'échéance, Milo crée une demande de confirmation précise
        (identifiant unique, valable 1 h, pour cet agent seulement) et
        attend. Seul le clic de confirmation de Maxence portant cet
        identifiant ouvre la page du jeu ; ensuite c'est Maxence qui
        clique dans le jeu. Un confirm=True sans la bonne demande, une
        demande expirée, en pause ou déjà utilisée n'ouvre rien.
        """
        agents = self._agents()
        agent = self._find_agent(agents, agent_id)
        act = dict(agent.get("action") or {})
        act["type"] = act.get("type") if act.get("type") in self.AGENT_ACTIONS else "remind"
        # Les packs sont toujours irréversibles, même si un ancien réglage
        # stocké disait le contraire.
        irreversible = bool(act.get("irreversible")) or act["type"] == "game_packs"
        now = now or time.time()
        result = {"agent_id": agent_id, "name": agent["name"], "action": act["type"],
                  "open_url": "", "prompt": "", "message": "", "project_id": "",
                  "awaiting_confirmation": False, "confirmation_id": ""}
        confirming = False
        if act["type"] in ("open_page", "game_packs"):
            url = str(act.get("url") or "")
            u = urlparse(url)
            if not url or u.scheme != "https" or not u.netloc or u.username or u.password:
                agent["awaiting_confirmation"] = False
                agent["confirmation_id"] = ""
                agent["confirmation_expires"] = None
                result["message"] = (
                    f"« {agent['name']} » n'a pas d'adresse https de page valide : Milo "
                    "n'ouvre rien. Supprime cet agent et recrée-le avec l'adresse de la "
                    "page des packs, par exemple https://le-site-du-jeu.example/packs.")
                status = "adresse de page manquante"
                return self._finish_agent_run(agents, agent, result, status, now,
                                              advance_schedule=not confirm)
        if irreversible:
            pending_id = str(agent.get("confirmation_id") or "")
            expires = agent.get("confirmation_expires") or 0
            valid_pending = bool(agent.get("awaiting_confirmation") and pending_id
                                 and expires > now)
            if confirm and valid_pending and confirmation_id \
                    and secrets.compare_digest(str(confirmation_id), pending_id):
                confirming = True
                # Confirmation à usage unique : consommée avant d'ouvrir.
                agent["awaiting_confirmation"] = False
                agent["confirmation_id"] = ""
                agent["confirmation_expires"] = None
            else:
                if valid_pending and not confirm:
                    # Demande déjà en attente : on garde la même, pour que
                    # le bouton affiché reste le bon.
                    cid = pending_id
                    note = "déjà en attente de ta confirmation"
                else:
                    cid = uuid.uuid4().hex
                    agent["confirmation_id"] = cid
                    agent["confirmation_expires"] = now + self.AGENT_CONFIRM_TTL
                    note = ("confirmation trop ancienne ou pas la bonne demande : "
                            "Milo redemande" if confirm else "confirmation demandée")
                agent["awaiting_confirmation"] = True
                result["awaiting_confirmation"] = True
                result["confirmation_id"] = cid
                result["message"] = (
                    f"« {agent['name']} » est prêt ({note}), mais Milo n'ouvre jamais les "
                    "packs tout seul et ne dépense jamais de diamants. Clique "
                    "« Confirmer et ouvrir la page » si tu veux : Milo ouvrira seulement "
                    "la page du jeu, et c'est toi qui cliqueras dans le jeu. "
                    "Si le jeu interdit l'automatisation, respectez ses règles.")
                status = "en attente de confirmation"
                return self._finish_agent_run(agents, agent, result, status, now,
                                              advance_schedule=not confirm)
        if act["type"] == "open_page":
            result["open_url"] = act["url"]
            result["message"] = f"Page ouverte pour « {agent['name']} » : {act['url']}"
            status = "page ouverte"
        elif act["type"] == "game_packs":
            result["open_url"] = act["url"]
            result["message"] = ("Page du jeu ouverte après ta confirmation : à vous de cliquer "
                                 "pour ouvrir les packs. Milo n'a rien dépensé (aucun diamant) "
                                 "et n'a cliqué à votre place dans le jeu.")
            status = "confirmé par Maxence, page ouverte"
        elif act["type"] == "prepare_prompt":
            result["prompt"] = act.get("prompt") or ""
            result["message"] = f"Prompt préparé pour « {agent['name']} » : copiez-le dans la page IA de votre choix."
            status = "prompt préparé"
        elif act["type"] == "launch_project":
            project = self.create(act.get("project_idea") or "", source="agent")
            if launch:
                self.run_async(project["id"])
            result["project_id"] = project["id"]
            result["message"] = f"Projet lancé par l'agent « {agent['name']} » : {act.get('project_idea') or ''}"
            status = "projet lancé"
        else:  # remind
            result["message"] = act.get("message") or f"Rappel de l'agent « {agent['name']} »."
            status = "rappel"
        return self._finish_agent_run(agents, agent, result, status, now,
                                      advance_schedule=not confirming)

    def _finish_agent_run(self, agents, agent, result, status, now, advance_schedule=True):
        agent["last_run"] = now
        # Confirmer ne décale pas la prochaine échéance : elle a été fixée
        # quand la demande de confirmation a été créée.
        if advance_schedule and agent.get("enabled"):
            agent["next_run"] = self._next_run(agent["schedule"], after=now)
        agent.setdefault("log", []).append(
            {"at": now, "status": status, "message": result["message"][:500]})
        agent["log"] = agent["log"][-30:]
        result["status"] = status
        self._save_agents(agents)
        self._journal({"kind": "agent", "agent": agent["id"], "name": agent["name"],
                       "action": result["action"], "status": status})
        return result

    def run_due_agents(self, now=None):
        """Exécute les agents arrivés à échéance (appelé par le planificateur)."""
        now = now or time.time()
        out = []
        for agent in self._agents():
            if agent.get("enabled") and agent.get("next_run") and agent["next_run"] <= now:
                try:
                    # confirm=False toujours ici : le planificateur ne
                    # confirme jamais à la place de Maxence.
                    out.append(self.run_agent(agent["id"], confirm=False, now=now))
                except Exception as e:
                    out.append({"agent_id": agent["id"], "name": agent.get("name", ""),
                                "open_url": "", "awaiting_confirmation": False,
                                "status": "erreur", "message": str(e)[:300]})
        return out

    def _scheduler_loop(self):
        while True:
            time.sleep(30)
            try:
                self.run_due_agents()
            except Exception:
                pass  # un agent en erreur ne doit jamais arrêter Milo


    def reset_learning(self):
        """Réinitialise l'apprentissage local (réversible : journal archivé, pas effacé)."""
        with self._lock:
            if self.journal_path.is_file():
                archive = self.dir / f"journal-archive-{int(time.time())}.jsonl"
                self.journal_path.replace(archive)
                return {"reset": True, "archive": archive.name}
            return {"reset": True, "archive": ""}

    def _rank_providers(self, task_type, difficulty, avail, prices, learned, min_tier=None,
                        excluded=frozenset()):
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
            if pid in excluded:
                continue  # IA en pause : aucune tâche, ni API ni Page Edge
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
                    if difficulty == "facile" and task_type in ("architecture", "review", "general"):
                        score += 5  # cadrage/revue simple : local, pas besoin d'Edge
            else:
                score -= min(30.0, estimate * 400)  # le coût compte, sans écraser le point fort
            score -= order_hint.get(pid, 9) * 0.01  # départage seulement
            if custom:
                score -= custom.index(pid) * 0.01
            ranked.append({"provider": pid, "label": fiches[pid]["label"], "model": model,
                           "channel": "api", "channel_label": "API", "via_edge": False,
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
        """Modèle Ollama local pour planifier sans token, ou '' s'il n'y en a pas.
        Le chef local reste sans token ; si Ollama est en pause, les règles
        locales planifient à la place."""
        if "ollama" in self.paused_providers():
            return ""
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
    def plan(self, idea, extra_paused=()):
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
        # 1.9.5 : Edge connecté + réglage activé -> les pages IA concourent.
        # Une demande explicite (« via Edge », « pages IA »…) compte aussi :
        # les tâches partiront en Page Edge, reprenables même si Edge se
        # connecte après (copier/coller en secours).
        wants_edge = bool(re.search(r"\b(edge|pages? ia|dans mon navigateur)\b", idea, re.I))
        edge_active = self.edge_pages_setting() and (self.edge_status()["connected"] or wants_edge)
        paused = self.paused_providers(idea) | {p for p in extra_paused if p in PROVIDER_LABELS}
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
                min_tier=min(3, DIFFICULTY_TIER[t["difficulty"]] + bonus),
                excluded=paused)
            pages = self._page_candidates(t["type"], learned, t["difficulty"], edge_active,
                                          excluded=paused)
            merged = sorted(ranked + pages, key=lambda c: -c["score"])
            # Les deux canaux restent proposés et affichés (API / Page Edge).
            # Avec Edge connecté, le meilleur score gagne vraiment : Claude
            # et ChatGPT prennent leurs points forts via Edge, coût API 0.
            # Sans Edge, repli API gratuite/local. Jamais d'envoi automatique.
            t["candidates"] = merged[:6]
            t["channel"] = "api"
            t["channel_label"] = "API"
            t["via_edge"] = False
            t["edge_tab_url"] = ""
            t["edge_profile_id"] = t["edge_profile_label"] = ""
            t["account_id"] = t["account_label"] = ""
            t["accounts"] = []
            t["page_id"] = t["page_url"] = t["manual_status"] = t["prompt"] = ""
            if ranked or pages:
                best = merged[0] if edge_active else (ranked[0] if ranked else pages[0])
                self._apply_candidate(t, best)
                if paused:
                    labels = ", ".join(PROVIDER_LABELS[p] for p in sorted(paused))
                    who = "le local" if best["provider"] == "ollama" else best["label"]
                    t["why"] += f" {labels} en pause : aucune tâche pour elle, " \
                                f"{TASK_TYPES[t['type']].lower()} par {who}."
                t["prompt"] = (f"Projet : {idea[:500]}\nTâche ({TASK_TYPES[t['type']]}) : {t['brief']}"
                               "\nRéponds en français, de façon complète mais sans bavardage.")
            else:
                t["provider"], t["model"], t["tier"], t["estimate_usd"] = "", "", 0, 0.0
                t["why"] = ""
                t["channel"] = "api"
                t["status"] = "bloquée"
                t["error"] = "Aucune IA disponible pour cette tâche (clé manquante ou Ollama arrêté)."
            total += t.get("estimate_usd", 0.0)
        return {"idea": idea, "planner": planner, "tasks": tasks,
                "distribution": [t["why"] for t in tasks if t.get("why")],
                "learning_notes": learned["notes"],
                "free_mode": self.free_mode(),
                "paused_providers": sorted(paused),
                "edge_pages_active": edge_active,
                "estimate_usd": 0.0 if self.free_mode() else round(total, 6),
                "budget_usd": 0.0 if self.free_mode() else float(self.settings.get("milo_budget_project_usd", 5.0) or 0)}

    # ------------------------------------------------------------------ persistance
    def _path(self, pid):
        return self.dir / f"{pid}.json"

    def _save(self, project):
        with self._lock:
            # Anti-écrasement entre threads : un run en arrière-plan qui
            # sauvegarde sa copie ne doit pas effacer un message de chat ou
            # des tâches ajoutés entre-temps (ex. depuis Milo mobile).
            existing = self.get(project["id"])
            if existing:
                seen = {(c.get("at"), c.get("role"), c.get("text"))
                        for c in project.get("chat") or []}
                extra_chat = [c for c in existing.get("chat") or []
                              if (c.get("at"), c.get("role"), c.get("text")) not in seen]
                if extra_chat:
                    project["chat"] = sorted(
                        list(project.get("chat") or []) + extra_chat,
                        key=lambda c: c.get("at") or 0)
                known = {t.get("id") for t in project.get("tasks") or []}
                extra_tasks = [t for t in existing.get("tasks") or []
                               if t.get("id") not in known]
                if extra_tasks:
                    project["tasks"] = list(project.get("tasks") or []) + extra_tasks
            project["updated"] = time.time()
            tmp = self._path(project["id"]).with_suffix(
                f".{threading.get_ident()}.tmp")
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
        # Version de la règle d'assemblage : un ancien résultat final
        # choisi par longueur est réassemblé une fois avec la règle
        # « tâche code la plus récente », même si les morceaux n'ont
        # pas changé.
        h.update(b"assemblage:tache-code-la-plus-recente")
        for t in self._done_tasks(project):
            h.update(t["id"].encode()); h.update(str(t.get("completed_at") or "").encode())
            h.update((t.get("result") or "").encode("utf-8"))
        for f in self.project_files(project["id"]):
            if f["kind"] == "image" and not f["path"].startswith("resultat/"):
                h.update(f"{f['path']}:{f['bytes']}".encode())
        return h.hexdigest()

    def _html_candidates(self, project):
        """Pages HTML candidates au résultat final, meilleure d'abord.

        Le résultat final est la tâche code la plus récente : une
        réparation plus courte remplace l'ancien code cassé, même si
        l'ancien était beaucoup plus long. Aucun choix par longueur.
        Ordre : type de tâche (code d'abord), puis récence de la tâche
        (completed_at si connu, sinon ordre dans le projet — les tâches
        de réparation sont ajoutées à la fin), puis dernier document
        complet de la réponse."""
        done = self._done_tasks(project)
        index = {t["id"]: i for i, t in enumerate(project.get("tasks") or [])}
        out = []
        for t in done:
            try:
                completed = float(t.get("completed_at") or 0)
            except (TypeError, ValueError):
                completed = 0.0
            for doc_index, doc in enumerate(
                    extract_html_documents(t.get("result") or "")):
                score = (self._HTML_PRIORITY.get(t["type"], 15),
                         completed, index.get(t["id"], 0), doc_index)
                out.append((score, t, doc))
        return sorted(out, key=lambda c: c[0], reverse=True)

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
        paused = self._project_paused(project)  # pause respectée aussi ici
        order = [pid for pid in order if pid not in paused]
        prompt = (f"Projet : {project['idea'][:500]}\nAssemble ces morceaux HTML en UNE page "
                  "HTML complète et fonctionnelle (<!doctype html>…</html>), CSS et JavaScript "
                  "intégrés, sans aucune ressource réseau. Réponds uniquement par le code HTML.\n\n"
                  + "\n\n".join(fragments)[:ORDER_RESULT_MAX_CHARS])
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
        incomplete_html = [t["title"] for t in done
                           if has_incomplete_html(t.get("result") or "")]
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
        broken = []
        repair_task_id = ""
        local_repairs = []
        if candidates:
            _, base_task, page = candidates[0]
            # Le site final = le HTML complet de la tâche code, SEUL et
            # intact. Bug réel « le jeu ne se lance pas » : Milo injectait
            # les textes ChatGPT/Gemini en <section> avant </body>, ce qui
            # cassait la mise en page plein écran du jeu. Les autres
            # morceaux vivent à côté (resultat/morceaux.md), jamais dans
            # la page du jeu.
            others = [t for t in done if t["id"] != base_task["id"]]
            if others or images:
                lines = [f"# Morceaux des autres IA — {project['idea']}", "",
                         "Ces textes ne sont pas mélangés à la page du site "
                         "(index.html reste le code complet, intact).", ""]
                for t in others:
                    lines += [f"## {t['title']} ({t['provider']})", "",
                              (t.get("result") or "").strip(), ""]
                for img in images:
                    lines += [f"![{img['name']}]({img['path']})", ""]
                (out / "morceaux.md").write_text("\n".join(lines), encoding="utf-8")
            broken = validate_html_page(page)
            if broken:
                # 1.9.10 : Milo répare d'abord tout seul en local
                # (règles + Ollama), sans redonner le code aux IA.
                page, local_repairs, broken = self._local_repair(
                    page, broken, complete)
            if broken:
                repair_task_id = base_task["id"]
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
            + (f"\nAttention, projet incomplet : il manque {', '.join(missing)}.\n" if missing else "")
            + (f"\nAttention, HTML incomplet (pas de </html>) dans : "
               f"{', '.join(incomplete_html)}. Le site assemblé peut être "
               "cassé ou pas jouable : relance cette tâche ou demande à "
               "l'IA le code complet.\n" if incomplete_html else "")
            + (f"\nMilo a réparé tout seul, en local : "
               f"{', '.join(local_repairs)}.\n" if local_repairs else "")
            + (f"\nAttention, page finale cassée : {'; '.join(broken)}. "
               "Milo a essayé de réparer tout seul, ça n'a pas suffi : "
               "clique « Réparer » dans Milo pour renvoyer le code à "
               "l'IA code pour correction.\n" if broken else ""),
            encoding="utf-8")
        status = ("assemblé (cassé)" if broken
                  else "assemblé (incomplet)" if incomplete_html
                  else "assemblé (partiel)" if missing else "assemblé")
        message = (f"Résultat final assemblé par Milo à partir de {len(done)} morceau(x) des IA : "
                   "il s'ouvre à droite de l'écran."
                   + (f" Attention, il manque : {', '.join(missing)}." if missing else "")
                   + (f" Attention, HTML incomplet (pas de </html>) dans : "
                      f"{', '.join(incomplete_html)} : le site peut être cassé "
                      "ou pas jouable, ce n'est pas un site final complet. "
                      "Relance cette tâche pour récupérer le code entier."
                      if incomplete_html else "")
                   + (f" Milo a réparé tout seul, en local, sans redonner "
                      f"le code aux IA : {', '.join(local_repairs)}."
                      if local_repairs else "")
                   + (f" Attention, la page finale est cassée : {'; '.join(broken)}. "
                      "Milo a essayé de réparer tout seul, ça n'a pas suffi. "
                      "Clique « Réparer » ci-dessous : Milo renverra le code "
                      "à l'IA code pour correction, au lieu d'un aperçu blanc."
                      if broken else ""))
        return {"status": status, "kind": kind, "path": path,
                "preview_path": "resultat/index.html", "message": message,
                "sources": sources, "assembled_by": assembled_by, "cost_usd": 0.0,
                "missing": missing, "incomplete_html": incomplete_html,
                "broken_html": broken, "repair_task_id": repair_task_id,
                "local_repairs": local_repairs,
                "assembled_at": time.time()}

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
            # Repli : le morceau le plus récent devient le résultat montré,
            # avec un message clair. Rien n'est perdu : les morceaux
            # restent en place. Jamais de choix par longueur : une
            # réparation courte remplace l'ancien code cassé plus long.
            out = ws / "resultat"
            out.mkdir(exist_ok=True)
            candidates = self._html_candidates(project)
            if candidates:
                (out / "index.html").write_text(candidates[0][2], encoding="utf-8")
                kind, path = "site", "resultat/index.html"
            else:
                index = {t["id"]: i for i, t in enumerate(project.get("tasks") or [])}
                best = max(done, key=lambda t: (
                    self._HTML_PRIORITY.get(t["type"], 15),
                    float(t.get("completed_at") or 0)
                    if isinstance(t.get("completed_at"), (int, float)) else 0.0,
                    index.get(t["id"], 0)))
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
                                f"({str(e)[:160]}). Milo montre le morceau le plus récent des IA à la place ; "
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
        out = {k: d.get(k) for k in ("id", "idea", "title", "status", "created", "updated",
                                     "estimate_usd", "spent_usd", "source", "legacy_id")}
        out["chat_count"] = len(d.get("chat") or [])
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
        detail["tasks"] = [dict(t) for t in project.get("tasks") or []]
        for t in detail["tasks"]:
            if t.get("channel") == "page" and t.get("provider") in self.EDGE_SITES:
                t["accounts"] = [a for a in self.ai_accounts()
                                 if a["provider"] == t["provider"]]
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
                raw = final_file.read_text(encoding="utf-8", errors="replace")
                content = raw[:RESULT_MAX_CHARS]
            except OSError:
                content = ""
            if content.strip():
                out.append({"name": "resultat/index.html", "final": True,
                            "source": "résultat final assemblé par Milo", "content": content,
                            "truncated": len(raw) > RESULT_MAX_CHARS,
                            "version": hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]})
        if ws and ws.is_dir():
            for f in self.project_files(project["id"]):
                if f["kind"] != "site" or f["path"] == "resultat/index.html" or len(out) >= 10:
                    continue
                try:
                    raw = (ws / f["path"]).read_text(
                        encoding="utf-8", errors="replace")
                    content = raw[:RESULT_MAX_CHARS]
                except OSError:
                    continue
                key = hashlib.sha256(content.encode("utf-8")).hexdigest()
                if content.strip() and key not in seen:
                    seen.add(key)
                    out.append({"name": f["path"], "source": "fichier du projet",
                                "content": content,
                                "truncated": len(raw) > RESULT_MAX_CHARS,
                                "version": key[:12]})
        for t in project.get("tasks") or []:
            for doc in extract_html_documents(t.get("result") or ""):
                if len(out) >= 10:
                    break
                key = hashlib.sha256(doc.encode("utf-8")).hexdigest()
                if key not in seen:
                    seen.add(key)
                    out.append({"name": "index.html" if not out else f"site-{len(out) + 1}.html",
                                "source": f"réponse de {t.get('provider') or 'l’IA'}",
                                "content": doc[:RESULT_MAX_CHARS],
                                "truncated": len(doc) > RESULT_MAX_CHARS,
                                "version": key[:12]})
        if sign:
            for i, site in enumerate(out):
                what = "milo:%s:%d" % (project["id"], i)
                site["url"] = "/sandbox/milo/%s/%d?s=%s&v=%s" % (project["id"], i, sign(what), site.get("version") or "")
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
            raw = target.read_text(encoding="utf-8", errors="replace")
            out["content"] = raw[:RESULT_MAX_CHARS]
            out["truncated"] = len(raw) > RESULT_MAX_CHARS
            if sign and ext in (".html", ".htm"):
                what = "milofile:%s:%s" % (pid, out["path"])
                out["preview_url"] = "/sandbox/milo-file/%s/%s?s=%s&v=%d-%d" % (pid, out["path"], sign(what), size, int(target.stat().st_mtime))
        else:
            out["note"] = "Aperçu non disponible pour ce type de fichier."
        return out

    def create(self, idea, source="local", approve_expensive=False):
        plan = self.plan(idea)
        project = {"id": uuid.uuid4().hex[:12], "created": time.time(), "source": source,
                   "status": "planifié", "spent_usd": 0.0, "spent_by_provider": {},
                   "approve_expensive": bool(approve_expensive), **plan}
        # Comme Claude : chaque projet a son chat dédié, à gauche, pour
        # demander des modifications ; le résultat final vit à droite.
        project["chat"] = [{"role": "assistant", "at": time.time(), "text":
            "Projet créé. J'ai découpé le travail et réparti les tâches selon "
            "les points forts de chaque IA. Écris-moi ici les modifications "
            "que tu veux : je relancerai les tâches nécessaires et le résultat "
            "final se mettra à jour à droite."}]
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
        imported = ""
        if project.get("import_context"):
            imported = ("\n" + project["import_context"]
                        + "\nReprends le code existant, ne recommence pas de zéro.")
        elif project.get("import_summary"):
            imported = (f"\nÉtat du projet importé : {project['import_summary']}"
                        "\nReprends le code existant, ne recommence pas de zéro.")
        return (f"Projet : {project['idea'][:500]}\nTâche ({TASK_TYPES[task['type']]}) : {task['brief']}"
                f"{imported}{ctx}\nRéponds en français, de façon complète mais sans bavardage.")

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
            paused = self.paused_providers() | set(project.get("paused_providers") or [])
            ranked = [c["provider"] for c in self._rank_providers(
                task["type"], task["difficulty"], avail, prices, self.learning(),
                excluded=paused)]
            order = [p for p in (ranked or FREE_ROUTING.get(task["type"], FREE_ROUTING["general"]))
                     if p not in paused]
            providers = ([task["provider"]] if task["provider"] in FREE_PROVIDERS
                         and task["provider"] not in paused else []) + \
                [pid for pid in order if pid != task["provider"]]
            if "ollama" in providers:  # le local, illimité, toujours en dernier repli
                providers.remove("ollama")
                providers.append("ollama")
        else:
            paused = self.paused_providers() | set(project.get("paused_providers") or [])
            providers = [] if task["provider"] in paused else [task["provider"]]
            if not providers:
                task["status"] = "bloquée"
                task["error"] = (f"{PROVIDER_LABELS.get(task['provider'], task['provider'])} "
                                 "est en pause : réactive-la dans Modèles, ou relance le projet.")
                return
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
                    task["completed_at"] = time.time()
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
                        task["completed_at"] = time.time()
                        task["error"] = f"Résultat gardé malgré le contrôle local : {why}."
                        if fallbacks:
                            task["error"] += " Replis gratuits : " + ", ".join(fallbacks) + "."
                        return
                    fallbacks.append(f"{provider} insuffisant ({why})")
                    break
                if tier >= 3:
                    task["result"] = text
                    task["status"] = "terminée (à relire)"
                    task["completed_at"] = time.time()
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
                for t in project["tasks"]:
                    if t.get("channel") == "page" and not t["status"].startswith("terminée") \
                            and all(d in done for d in t["depends_on"]) \
                            and t.get("manual_status") not in (
                                "envoyée, en attente du résultat",
                                "en attente de ton clic Envoyer dans Edge",
                                "clique Récupérer le résultat"):
                        t["manual_status"] = "à envoyer"
                        t["status"] = "à envoyer"
                        t["prompt"] = self._task_prompt(project, t)
                ready = [t for t in project["tasks"]
                         if t.get("channel") != "page"
                         and t["status"] in ("à faire", "en attente de validation", "échec")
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
                self._chat_done_note(project)
            statuses = [t["status"] for t in project["tasks"]]
            if all(s.startswith("terminée") for s in statuses):
                project["status"] = "terminé"
            elif any(s == "en attente de validation" for s in statuses):
                project["status"] = "en attente de validation"
            elif any(t.get("channel") == "page" and not t["status"].startswith("terminée")
                     for t in project["tasks"]):
                project["status"] = "en attente d'envoi manuel"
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

    # -------------------------------------------------- chat du projet (comme Claude)
    _SMALL_REPAIR_WORDS = re.compile(
        r"répar|repar|corrig|faute|bug|erreur|cassé|casse|marche pas|"
        r"ne se lance|écran bleu|ecran bleu|remplace|renomme|petite?\s+"
        r"(réparation|reparation|modification|correction)", re.I)
    _RENAME_PATTERNS = (
        re.compile(r"\b([A-Za-z_$][\w$]*)\s*(?:→|->|=>)\s*([A-Za-z_$][\w$]*)\b"),
        re.compile(r"\bremplace[rz]?\s+([A-Za-z_$][\w$]*)\s+par\s+([A-Za-z_$][\w$]*)\b", re.I),
        re.compile(r"\brenomme[rz]?\s+([A-Za-z_$][\w$]*)\s+en\s+([A-Za-z_$][\w$]*)\b", re.I),
        re.compile(r"\bcorrige[rz]?\s+([A-Za-z_$][\w$]*)\s+en\s+([A-Za-z_$][\w$]*)\b", re.I),
    )

    def _small_local_chat_repair(self, project, text):
        """Petite réparation demandée dans le chat du projet (1.9.10,
        précision de Maxence : « les toutes petites réparations, ils
        puissent les faire tout seuls »). Constat réel : envoyer
        « RYON→RAYON » via le chat distant créait 5 nouvelles tâches
        Edge. Ici : renommage explicite, réparation d'une page cassée
        ou petite modification précise = traité en local (règles puis
        Ollama), AUCUNE tâche créée. Renvoie True si traité."""
        ws = self._workspace(project["id"])
        final_file = ws / "resultat" / "index.html"
        if not final_file.is_file():
            return False
        page = final_file.read_text(encoding="utf-8", errors="replace")
        if "</html" not in page.lower():
            return False
        problems = validate_html_page(page)
        fixes, fixed = [], page
        renames = []
        for pattern in self._RENAME_PATTERNS:
            renames += pattern.findall(text)
        for old, new in renames:
            if old != new and re.search(rf"\b{re.escape(old)}\b", fixed):
                fixed = _replace_js_identifier(fixed, old, new)
                fixes.append(f"renommage {old} → {new}")
        if fixes:
            remaining = validate_html_page(fixed)
            if len(remaining) > len(problems):
                return False
            if remaining:
                fixed, more, remaining = self._local_repair(fixed, remaining)
                fixes += more
            if remaining:
                return False
        elif problems and self._SMALL_REPAIR_WORDS.search(text):
            fixed, fixes, remaining = self._local_repair(page, problems)
            if not fixes or remaining:
                return False
        elif len(text) <= 400 and self._SMALL_REPAIR_WORDS.search(text):
            # Petite modification précise : modèle local seulement,
            # acceptée uniquement si la page reste valide.
            model = ""
            if "ollama" not in self.paused_providers():
                try:
                    model = next((r for r in self.brain.available()
                                  if r.startswith("ollama:")), "")
                except Exception:
                    model = ""
            if not model:
                return False
            try:
                out = self.brain.complete(
                    model, "Tu fais de toutes petites modifications de code HTML/JS.",
                    [{"role": "user", "content":
                      f"Applique uniquement cette petite modification : {text}\n"
                      "Réponds uniquement par la page HTML complète modifiée "
                      "(<!DOCTYPE html>…</html>), sans rien changer d'autre.\n\n"
                      f"Code actuel :\n{page}"}],
                    max_tokens=8000, temperature=0.2)
                reply = out[0] if isinstance(out, tuple) else out
            except Exception:
                return False
            docs = extract_html_documents(reply or "")
            if not docs or docs[0] == page or len(docs[0]) < len(page) // 2:
                return False
            if validate_html_page(docs[0]):
                return False
            fixed, fixes = docs[0], [f"petite modification par le modèle local "
                                     f"({model.split(':', 1)[1]})"]
        else:
            return False
        final_file.write_text(fixed, encoding="utf-8")
        final = dict(project.get("final") or {})
        final.update({
            "status": "assemblé", "kind": "site",
            "path": "resultat/index.html",
            "preview_path": "resultat/index.html",
            "broken_html": [], "repair_task_id": "",
            "local_repairs": list(final.get("local_repairs") or []) + fixes,
            "message": ("Milo a fait cette petite réparation tout seul, "
                        "en local, sans créer de tâches pour les IA : "
                        + ", ".join(fixes)
                        + ". Le résultat final est mis à jour à droite.")})
        project["final"] = final
        project.setdefault("chat", []).append(
            {"role": "assistant", "at": time.time(), "text":
             "Fait tout seul en local, sans redonner le code aux IA : "
             + ", ".join(fixes)
             + ". Aucune tâche Edge créée. Le résultat final est mis à "
               "jour à droite, relance l'aperçu pour vérifier."})
        self._save(project)
        return True

    def chat_message(self, pid, text, launch=True):
        """Message dans le chat du projet : Milo planifie la modification,
        répartit les tâches selon les points forts, exécute, réassemble.
        Le résultat final à droite se met à jour tout seul."""
        text = (text or "").strip()
        if len(text) < 2:
            raise ValueError("Écris la modification que tu veux.")
        with self._lock:
            project = self.get(pid)
            if not project:
                raise ValueError("Projet Milo introuvable.")
            project.setdefault("chat", []).append(
                {"role": "user", "at": time.time(), "text": text[:4000]})
            # 1.9.10 : toute petite réparation précise = Milo la fait
            # tout seul en local, sans redécouper en tâches IA/Edge.
            if self._small_local_chat_repair(project, text):
                return self.get(pid)
            final = (project.get("final") or {}).get("message") or ""
            idea = (f"Modifier le projet existant « {project.get('title') or project['idea'][:200]} ». "
                    f"Modification demandée : {text[:1500]}. "
                    "Reprends le résultat actuel, applique uniquement cette modification, "
                    "et livre le résultat final complet mis à jour.")
            plan = self.plan(idea, extra_paused=project.get("paused_providers") or ())
            project["paused_providers"] = plan["paused_providers"]
            stamp = uuid.uuid4().hex[:6]
            new_tasks = []
            for i, t in enumerate(plan["tasks"]):
                t = dict(t)
                t["id"] = f"m{stamp}-{i}-{t['id']}"
                t["depends_on"] = [f"m{stamp}-{plan['tasks'].index(next(x for x in plan['tasks'] if x['id'] == d))}-{d}"
                                   for d in t.get("depends_on") or []]
                t["brief"] = (f"{t['brief']}\n\nModification demandée dans le chat du projet : {text[:1000]}"
                              + (f"\nÉtat actuel : {final[:400]}" if final else ""))
                t["prompt"] = self._task_prompt(project, t)
                new_tasks.append(t)
            project["tasks"] = list(project.get("tasks") or []) + new_tasks
            project["estimate_usd"] = 0.0 if self.free_mode() else round(
                float(project.get("estimate_usd") or 0) + plan["estimate_usd"], 6)
            project["status"] = "planifié"
            who = " ; ".join(t.get("why") or t["title"] for t in new_tasks)
            project["chat"].append({"role": "assistant", "at": time.time(), "text":
                f"C'est noté. Je répartis la modification : {who}. "
                "Le résultat final se mettra à jour à droite dès que c'est prêt."})
            self._save(project)
        if launch:
            self.run_async(pid)
        return self.get(pid)

    def _chat_done_note(self, project):
        final = project.get("final") or {}
        if final.get("message"):
            project.setdefault("chat", []).append(
                {"role": "assistant", "at": time.time(),
                 "text": f"Résultat final mis à jour à droite. {final['message']}"})

    # -------------------------------------------------- migration anciens projets
    def migrate_legacy_projects(self, workspace, store):
        """Anciens Projets (conversations, artefacts, images, notes, souvenirs)
        -> projets Milo avec chat, sans perte. Les anciennes données restent
        intactes sur le disque : retour arrière = supprimer les projets
        migrés (legacy_id) et le marqueur. Sauvegarde zip avant la 1re fois."""
        marker = self.dir / ".migration-anciens-projets.json"
        done = {}
        if marker.is_file():
            try:
                done = json.loads(marker.read_text(encoding="utf-8"))
            except ValueError:
                done = {}
        try:
            olds = workspace.projects(include_archived=True)
        except Exception:
            return {"migrated": 0, "already": len(done)}
        todo = [o for o in olds if str(o["id"]) not in done]
        if not todo:
            return {"migrated": 0, "already": len(done)}
        # Sauvegarde avant migration (base + projets Milo existants)
        home = self.dir.parent
        backup = home / f"sauvegarde-avant-migration-0.9.0-{int(time.time())}.zip"
        try:
            with zipfile.ZipFile(backup, "w", zipfile.ZIP_DEFLATED) as z:
                db = home / "jarvis.db"
                if db.is_file():
                    z.write(db, "jarvis.db")
                for f in self.dir.glob("*.json"):
                    z.write(f, f"milo_projects/{f.name}")
        except OSError:
            backup = None
        migrated = 0
        for old in todo:
            detail = workspace.project_detail(old["id"]) or old
            chat = [{"role": "assistant", "at": time.time(), "text":
                     f"Projet « {old['name']} » repris depuis l'ancien système. "
                     "Tes conversations et créations sont ci-dessous, rien n'a été perdu. "
                     "Écris-moi ici les modifications que tu veux."}]
            for conv in detail.get("conversations") or []:
                chat.append({"role": "assistant", "at": conv.get("updated") or time.time(),
                             "text": f"Conversation reprise : {conv.get('title') or 'sans titre'}"})
                try:
                    rows = workspace._q(
                        "SELECT role, content, created FROM messages WHERE conv_id=? ORDER BY id LIMIT 200",
                        (conv["id"],))
                except Exception:
                    rows = []
                for r in rows:
                    if (r.get("content") or "").strip():
                        chat.append({"role": "user" if r["role"] == "user" else "assistant",
                                     "at": r.get("created") or time.time(),
                                     "text": r["content"][:4000]})
            pieces = []
            if old.get("objective"):
                pieces.append(f"Objectif : {old['objective']}")
            if old.get("notes"):
                pieces.append(f"Notes : {old['notes']}")
            for m in detail.get("memories") or []:
                pieces.append(f"Souvenir : {m.get('content', '')}")
            for a in detail.get("artifacts") or []:
                try:
                    rows = workspace._q(
                        "SELECT content FROM artifact_versions WHERE artifact_id=? ORDER BY n DESC LIMIT 1",
                        (a["id"],))
                    content = rows[0]["content"] if rows else ""
                except Exception:
                    content = ""
                pieces.append(f"Création « {a.get('title', 'Artefact')} » :\n{content[:8000]}")
            project = {"id": uuid.uuid4().hex[:12], "created": old.get("created") or time.time(),
                       "source": "migration", "legacy_id": old["id"], "title": old["name"],
                       "idea": old.get("objective") or old["name"], "status": "terminé",
                       "spent_usd": 0.0, "spent_by_provider": {}, "approve_expensive": False,
                       "planner": "migration anciens projets", "estimate_usd": 0.0,
                       "budget_usd": 0.0, "free_mode": self.free_mode(),
                       "distribution": [], "learning_notes": [], "chat": chat,
                       "tasks": ([{"id": "repris", "type": "general", "title": "Contenu repris",
                                   "brief": "Contenu de l'ancien projet", "depends_on": [],
                                   "difficulty": "facile", "status": "terminée (repris)",
                                   "attempts": [], "result": "\n\n".join(pieces) or old["name"],
                                   "cost_usd": 0.0, "provider": "ollama", "model": "repris",
                                   "tier": 0, "estimate_usd": 0.0, "why": "", "channel": "api",
                                   "page_id": "", "page_url": "", "manual_status": "", "prompt": "",
                                   "candidates": []}] if pieces else [])}
            with self._lock:
                self._save(project)
                # Images/fichiers de l'ancien projet copiés dans l'espace Milo
                ws = self._workspace(project["id"])
                for group in ("images", "files"):
                    for r in detail.get(group) or []:
                        try:
                            src = workspace.resource_path(r["id"])
                            if src and Path(src).is_file():
                                dst = ws / "import" / Path(src).name
                                dst.parent.mkdir(parents=True, exist_ok=True)
                                dst.write_bytes(Path(src).read_bytes())
                        except Exception:
                            continue
                if project["tasks"]:
                    self._assemble(project)
                    self._save(project)
            done[str(old["id"])] = project["id"]
            migrated += 1
        marker.write_text(json.dumps(done, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"migrated": migrated, "already": len(done) - migrated,
                "backup": str(backup) if backup else ""}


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

    def submit_order(self, idea, approve_expensive=False, source="distant"):
        """Ordre reçu de Muse ou de Milo mobile (téléphone) : crée et lance."""
        if source not in ("distant", "mobile"):
            source = "distant"
        project = self.create(idea, source=source, approve_expensive=approve_expensive)
        self.run_async(project["id"])
        return {"order_id": project["id"], "status": project["status"],
                "estimate_usd": project["estimate_usd"],
                "tasks": [{"title": t["title"], "provider": t["provider"],
                           "model": t["model"]} for t in project["tasks"]]}

    def list_orders(self, limit=20):
        """Ordres récents envoyés à distance (Muse, Milo mobile), récents d'abord."""
        try:
            limit = max(1, min(50, int(limit)))
        except (TypeError, ValueError):
            limit = 20
        out = []
        for s in self.list_projects():
            if s.get("source") not in ("distant", "mobile"):
                continue
            out.append({"order_id": s["id"], "status": s["status"], "idea": s["idea"],
                        "source": s["source"], "created": s.get("created"),
                        "updated": s.get("updated"), "progress": s.get("progress"),
                        "final": s.get("final")})
            if len(out) >= limit:
                break
        return out

    def _final_text(self, p):
        """Résultat final lisible sur mobile (document texte, plafonné)."""
        final = p.get("final") or {}
        path = str(final.get("path") or "")
        if not path or path.endswith(".html"):
            return ""
        ws = self._workspace(p["id"])
        if not ws:
            return ""
        target = (ws / path).resolve()
        try:
            target.relative_to(ws.resolve())
        except ValueError:
            return ""
        if target.is_file() and target.suffix.lower() in (".md", ".txt"):
            return target.read_text(encoding="utf-8", errors="replace")[:ORDER_RESULT_MAX_CHARS]
        return ""

    def order_status(self, oid):
        p = self.get(oid)
        if not p:
            return None
        final = p.get("final") or {}
        return {"order_id": p["id"], "status": p["status"], "idea": p["idea"],
                "source": p.get("source", ""), "created": p.get("created"),
                "updated": p.get("updated"), "progress": self._progress(p.get("tasks")),
                "estimate_usd": p["estimate_usd"], "spent_usd": p.get("spent_usd", 0),
                "final": {k: final.get(k) for k in ("status", "kind", "path", "message")} if final else None,
                "final_text": self._final_text(p),
                "chat": [{"role": c.get("role"), "at": c.get("at"),
                          "text": str(c.get("text") or "")[:2000]}
                         for c in (p.get("chat") or [])[-20:]],
                "tasks": [{"title": t["title"], "status": t["status"],
                           "provider": t["provider"], "model": t["model"],
                           "channel": t.get("channel", "api"),
                           "manual_status": t.get("manual_status", ""),
                           "result": (t.get("result") or "")[:ORDER_RESULT_MAX_CHARS],
                           "result_chars": len(t.get("result") or ""),
                           "result_truncated": len(t.get("result") or "")
                           > ORDER_RESULT_MAX_CHARS}
                          for t in p["tasks"]]}


def make_remote_handler(milo: Milo):
    """API distante + Milo mobile (PWA), authentifiée par jeton Bearer.

    Routes : GET /milo/health · GET /milo/mobile/ (coquille PWA, sans jeton,
             l'API derrière exige le jeton) · GET/POST /milo/orders
             GET /milo/orders/<id> · POST /milo/orders/<id>/chat
    À n'exposer que sur un réseau privé (Tailscale) : voir README.
    L'interface locale (8765) n'est jamais servie ici.
    """
    mobile_dir = Path(__file__).resolve().parent.parent / "web" / "mobile"
    mobile_files = {"/milo/mobile/": ("index.html", "text/html; charset=utf-8"),
                    "/milo/mobile/index.html": ("index.html", "text/html; charset=utf-8"),
                    "/milo/mobile/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
                    "/milo/mobile/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
                    "/milo/mobile/icon.svg": ("icon.svg", "image/svg+xml")}

    class Handler(BaseHTTPRequestHandler):
        server_version = "Milo"

        def log_message(self, *a):
            pass

        def _send(self, body, code, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                             "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                             "connect-src 'self'; worker-src 'self'; manifest-src 'self'; "
                             "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       code, "application/json; charset=utf-8")

        def _host_ok(self):
            """Garde d'hôte/origine : local ou réseau privé Tailscale uniquement."""
            host = (self.headers.get("Host") or "").strip().lower()
            hostname = host.rsplit(":", 1)[0].strip("[]") if host else ""
            if hostname not in ("127.0.0.1", "localhost", "::1") and not hostname.endswith(".ts.net"):
                return False
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                o = urlparse(origin)
                if o.scheme not in ("http", "https") or (o.netloc or "").lower() != host:
                    return False
            return True

        def _auth(self):
            presented = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
            return milo.check_remote_token(presented)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 100_000:
                raise ValueError("Ordre trop volumineux.")
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}

        def _dispatch(self, method):
            parsed = urlparse(self.path)
            path = parsed.path
            if not self._host_ok():
                return self._json({"error": "Accès refusé : Milo mobile passe par ton réseau privé Tailscale, pas par Internet."}, 403)
            if path == "/milo/health" and method == "GET":
                return self._json({"app": "milo", "ok": True})
            if method == "GET" and path in ("/milo/mobile", "/milo/mobile/"):
                name, ctype = mobile_files["/milo/mobile/"]
                f = mobile_dir / name
                if not f.is_file():
                    return self._json({"error": "Milo mobile introuvable sur ce PC."}, 404)
                return self._send(f.read_bytes(), 200, ctype)
            if method == "GET" and path in mobile_files:
                name, ctype = mobile_files[path]
                f = mobile_dir / name
                if not f.is_file():
                    return self._json({"error": "Fichier Milo mobile introuvable."}, 404)
                return self._send(f.read_bytes(), 200, ctype)
            if not self._auth():
                return self._json({"error": "Jeton d'accès distant invalide ou absent."}, 401)
            try:
                if path == "/milo/orders" and method == "GET":
                    from urllib.parse import parse_qs
                    limit = (parse_qs(parsed.query).get("limit") or ["20"])[0]
                    return self._json({"orders": milo.list_orders(limit)})
                if path == "/milo/orders" and method == "POST":
                    body = self._body()
                    return self._json(milo.submit_order(
                        str(body.get("idea") or ""), bool(body.get("approve_expensive")),
                        source=str(body.get("source") or "distant")), 201)
                m = re.match(r"^/milo/orders/([\w-]+)/chat$", path)
                if m and method == "POST":
                    if not milo.get(m.group(1)):
                        return self._json({"error": "Ordre introuvable."}, 404)
                    body = self._body()
                    milo.chat_message(m.group(1), str(body.get("text") or ""))
                    return self._json(milo.order_status(m.group(1)))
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
    if bind not in ("127.0.0.1", "localhost", "::1"):
        # Verrouillé sur ce PC : l'exposition passe par Tailscale Serve,
        # jamais par une écoute directe sur le réseau local ou public.
        raise ValueError("Accès distant refusé : Milo n'écoute qu'en local "
                         "(127.0.0.1), exposé ensuite par Tailscale Serve. "
                         "Remets milo_remote_bind à 127.0.0.1.")
    httpd = ThreadingHTTPServer((bind, int(port)), make_remote_handler(milo))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd
