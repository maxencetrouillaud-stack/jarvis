"""Chemins de données et paramètres persistants (settings.json)."""
import copy
import json
import os
import sys
import threading
from pathlib import Path


def data_dir() -> Path:
    env = os.environ.get("JARVIS_HOME")
    if env:
        p = Path(env)
    elif sys.platform == "win32":
        p = Path(os.environ.get("APPDATA", str(Path.home()))) / "Jarvis"
    else:
        p = Path.home() / ".jarvis"
    p.mkdir(parents=True, exist_ok=True)
    (p / "backups").mkdir(exist_ok=True)
    return p


DEFAULT_PERSONALITY = (
    "Tu es {name}, l'assistant personnel de {user}. Tu es direct, précis et chaleureux, "
    "avec une pointe d'humour discret. Tu réponds en français sauf demande contraire. "
    "Tu raisonnes étape par étape sur les problèmes complexes, tu dis clairement quand tu "
    "n'es pas sûr, et tu ne prétends jamais avoir fait une action que tu n'as pas faite."
)

DEFAULTS = {
    "assistant_name": "Milo",
    "user_name": "",
    "personality": DEFAULT_PERSONALITY,
    "default_model": "",          # "fournisseur:modèle"
    "model_picker_providers": ["ollama", "gemini"],  # fournisseurs affichés dans les listes de choix manuel ([] = tous ; les autres restent utilisables par Milo en coulisses)
    # Modèles précis affichés pour un fournisseur du sélecteur (les autres versions restent en coulisses).
    # Gemini : un seul modèle en secours, Helium (identifiant API gemini-helium, alias gemini-4-helium).
    "model_picker_only_models": {"gemini": ["gemini-helium", "gemini-4-helium"]},
    "auto_route": False,        # ancien routage automatique Milo : désactivé (voir milo_legacy_auto_route)
    "routes": {"code": "", "reasoning": "", "creative": "", "quick": "", "general": ""},
    "utility_model": "",          # modèle (idéalement rapide) pour mémoire / plans / vérification
    "embedding_model": "auto",    # "auto", "none" ou "fournisseur:modèle"
    "memory_auto_extract": True,
    "memory_top_k": 8,
    "search_past_conversations": True,
    "deep_mode_default": False,
    "orchestrator_decompose": "auto",   # "auto" : les tâches complexes sont découpées en étapes ; "jamais"
    "orchestrator_verify": "auto",      # "auto" (tâches complexes et réflexion approfondie), "toujours" ou "jamais"
    "orchestrator_max_steps": 6,        # étapes au plus pour une tâche décomposée
    "orchestrator_max_calls": 12,       # appels aux modèles au plus pour une seule réponse (garde-fou anti-boucle)
    "orchestrator_max_seconds": 300,    # durée maximale des étapes d'une réponse
    "memory_update_mode": "valider",    # mise à jour d'un souvenir existant : "valider" (vous décidez) ou "auto"
    "memory_query_expansion": True,     # demande personnelle sans résultat : recherche reformulée par le modèle
    "habits_in_context": True,          # transmettre au modèle le résumé des habitudes observées (20 messages au moins)
    "temperature": 0.7,
    "max_tokens": 4096,
    "history_chars": 24000,
    "backup_keep": 7,
    "kb_enabled": True,            # interroger la base de connaissances pendant les conversations
    "kb_top_k": 6,
    "kb_graph_auto": True,         # extraire les relations à l'import (un appel au modèle utilitaire)
    "kb_auto_categorize": True,
    "kb_require_validation": True, # les propositions d'enrichissement attendent votre accord
    "kb_stale_days": 180,
    "kb_wikipedia_lang": "fr",
    "kb_auto_links": True,         # relier chaque nouvelle connaissance à ce qui existe déjà
    "library_folder": "",          # dossier du PC indexé automatiquement (bibliothèque technique)
    "library_watch": False,        # réanalyser ce dossier régulièrement
    "library_scan_minutes": 10,
    "research_sources": {"wikipedia": True, "hal": True, "openalex": True, "arxiv": True, "web": True},
    "research_require_validation": True,   # rien n'entre dans la base sans votre accord
    "research_on_gap": "proposer",         # "proposer" une recherche quand la base ne sait pas, ou "jamais"
    "research_watch": True,                # veille : relancer les sujets suivis à leur échéance
    "update_check": True,          # chercher les mises à jour au démarrage puis toutes les 6 heures
    "update_repo": "",             # dépôt GitHub public des versions (vide : dépôt officiel de Milo)
    "voice_wake_word": "milo",   # mot-clé du mode mains libres
    "voice_handsfree": False,      # écoute permanente du mot-clé
    "voice_speak": True,           # lire les réponses à voix haute quand la demande est vocale
    "voice_barge_in": True,        # couper la parole de l'assistant en parlant
    "voice_name": "",              # voix de synthèse (vide = première voix française)
    "voice_rate": 1.05,
    "voice_silence_ms": 1300,      # silence qui marque la fin d'une phrase
    "voice_followup_s": 12,        # durée d'écoute après une réponse, sans redire le mot-clé
    "apps": None,                  # applications que l'assistant a le droit de lancer (None = liste d'origine)
    # --- espace de travail : missions multi-outils, artefacts, navigateur, images (0.7)
    "mission_auto_tools": True,    # Milo choisit seul les outils (images, artefacts, navigateur) depuis la conversation
    "mission_web_auto": True,      # une demande qui exige Internet déclenche une recherche web vérifiée
    "mission_confirm_plan": False, # valider chaque plan de mission avant son exécution
    "mission_max_steps": 8,
    "mission_max_seconds": 900,
    "mission_pages": 4,            # pages lues au plus par recherche web
    "mission_fix_attempts": 1,     # corrections automatiques d'un artefact en erreur
    "mission_runtime_check": True, # exécuter l'artefact dans un Chromium isolé pour y chercher les erreurs
    "browser_engine": "auto",      # "auto" (Chromium s'il est installé), "lecture" ou "chromium"
    "browser_agent_engine": "lecture",
    "browser_chromium_channel": "auto",   # navigateur piloté : auto (Edge sous Windows), msedge, chrome, chromium
    "browser_search_engine": "duckduckgo",  # moteur des recherches tapées dans la barre d'adresse (mode Chromium)
    "image_provider": "cloudflare",  # "cloudflare" (FLUX, gratuit dans une limite quotidienne) ou "gemini" (payant)
    "image_model": "",             # modèle Gemini (vide = modèle par défaut)
    "image_cf_model": "",          # modèle Cloudflare (vide = FLUX.2 [klein] 4B)
    "image_cf_account": "",        # identifiant de compte Cloudflare (le jeton est chiffré avec les autres clés)
    "image_comfy_url": "http://127.0.0.1:8000",   # ComfyUI sur ce PC (8000 : application ComfyUI ; 8188 : version portable)
    "image_comfy_model": "",       # checkpoint ComfyUI (vide = le premier disponible)
    "image_cf_base": "",           # adresse de l'API Cloudflare (vide = officielle ; utilisée par les tests)
    "image_size": "",              # "", "1K", "2K" ou "4K"
    "images_keep_days": 7,         # images générées non enregistrées : effacées après ce délai
    # --- Milo, mode chef de projet local (sans token pour Milo lui-même)
    "milo_free_mode": True,       # mode gratuit : local + paliers gratuits seulement (Claude/GPT en pause, budget 0)
    "milo_legacy_auto_route": False,  # ancien choix automatique par mots-clés : secondaire, désactivé par défaut
    "milo_routing": {},            # répartition manuelle par type de tâche (optionnel), ex. {"code": ["qwen", "anthropic"]}
    "milo_strengths": {},          # fiches points forts/faiblesses modifiées par l'utilisateur (notes 0-10 par type de tâche, voir milo.py)
    "milo_ai_pages": [],           # pages IA ajoutées par l'utilisateur (nom + adresse https ; aucun mot de passe, jamais)
    "milo_agents": [],             # agents planifiés de Milo (nom, horaire, action préparée, journal)
    "milo_prices": {},             # niveaux/prix approximatifs par fournisseur (voir milo.py)
    "milo_budget_project_usd": 5.0,     # plafond par projet (0 = pas de plafond)
    "milo_budget_provider_usd": {},     # plafonds par fournisseur, ex. {"anthropic": 2.0}
    "milo_approval_threshold_usd": 1.0, # validation demandée avant une étape estimée au-dessus
    "milo_parallel": 2,            # tâches indépendantes lancées en parallèle
    "milo_remote_enabled": False,  # file d'ordres distante (Muse -> Milo), désactivée par défaut
    "milo_remote_bind": "127.0.0.1",    # adresse d'écoute : mettre l'adresse Tailscale du PC
    "milo_remote_port": 8766,
    "milo_remote_allow_public": False,  # ne jamais exposer publiquement sans le vouloir explicitement
    "providers": {
        "anthropic": {"enabled": True, "base_url": "https://api.anthropic.com"},
        "openai": {"enabled": True, "base_url": "https://api.openai.com/v1"},
        "gemini": {"enabled": True, "base_url": "https://generativelanguage.googleapis.com/v1beta"},
        # Qwen (Alibaba Cloud Model Studio, région Singapour ; adresse modifiable dans l'onglet Modèles)
        "qwen": {"enabled": True, "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"},
        "ollama": {"enabled": True, "base_url": "http://127.0.0.1:11434"},
    },
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Settings:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self.data = copy.deepcopy(DEFAULTS)
        if path.exists():
            try:
                self.data = _merge(DEFAULTS, json.loads(path.read_text(encoding="utf-8")))
            except (ValueError, OSError):
                path.rename(path.with_suffix(".corrupt.json"))
        # Migration douce du renommage : l'ancien nom par défaut devient Milo,
        # sans écraser un nom personnalisé choisi par l'utilisateur.
        if self.data.get("assistant_name") == "Jarvis":
            self.data["assistant_name"] = "Milo"
        self.save()

    def get(self, key, default=None):
        with self._lock:
            return copy.deepcopy(self.data.get(key, default))

    def all(self) -> dict:
        with self._lock:
            return copy.deepcopy(self.data)

    def update(self, patch: dict) -> dict:
        allowed = set(DEFAULTS)
        with self._lock:
            clean = {k: v for k, v in patch.items() if k in allowed}
            self.data = _merge(self.data, clean)
            self.save()
            return copy.deepcopy(self.data)

    def save(self):
        with self._lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
