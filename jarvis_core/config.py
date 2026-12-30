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
    "utility_model": "",          # modèle (idéalement rapide) pour mémoire / plans / vérification
    "embedding_model": "auto",    # "auto", "none" ou "fournisseur:modèle"
    "memory_auto_extract": True,
    "memory_top_k": 8,
    "search_past_conversations": True,
    "deep_mode_default": False,
    "memory_update_mode": "valider",    # mise à jour d'un souvenir existant : "valider" (vous décidez) ou "auto"
    "memory_query_expansion": True,     # demande personnelle sans résultat : recherche reformulée par le modèle
    "habits_in_context": True,          # transmettre au modèle le résumé des habitudes observées (20 messages au moins)
    "temperature": 0.7,
    "max_tokens": 4096,
    "history_chars": 24000,
    "backup_keep": 7,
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
    # --- espace de travail : navigateur, artefacts et images affichés dans le chat/projet
    "browser_engine": "auto",      # "auto" (Chromium s'il est installé), "lecture" ou "chromium"
    "browser_chromium_channel": "auto",   # navigateur piloté : auto (Edge sous Windows), msedge, chrome, chromium
    "browser_search_engine": "google",  # moteur des recherches tapées dans la barre d'adresse (mode Chromium) ; Google par défaut (0.9.1), changeable dans Réglages > Navigateur
    "browser_search_google_migrated": False,  # interne (0.9.1) : migration unique de l'ancien défaut DuckDuckGo vers Google déjà faite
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
    "milo_edge_pages_free": True,  # pages Edge déjà connectées utilisables en mode gratuit (abonnements, coût API 0) quand le connecteur Edge est appairé
    "milo_paused_providers": [],   # IA en pause (ex. ["anthropic"] sans tokens Claude) : aucune tâche, ni API ni Page Edge ; réversible dans Modèles
    "milo_routing": {},            # répartition manuelle par type de tâche (optionnel), ex. {"code": ["qwen", "anthropic"]}
    "milo_strengths": {},          # fiches points forts/faiblesses modifiées par l'utilisateur (notes 0-10 par type de tâche, voir milo.py)
    "milo_ai_pages": [],           # pages IA ajoutées par l'utilisateur (nom + adresse https ; aucun mot de passe, jamais)
    "milo_ai_accounts": [],        # comptes par IA (principal/secondaire…), chacun relié à un profil Edge ; choix manuel, aucune bascule cachée
    "milo_agents": [],             # agents planifiés de Milo (nom, horaire, action préparée, journal)
    "milo_prices": {},             # niveaux/prix approximatifs par fournisseur (voir milo.py)
    "milo_budget_project_usd": 5.0,     # plafond par projet (0 = pas de plafond)
    "milo_budget_provider_usd": {},     # plafonds par fournisseur, ex. {"anthropic": 2.0}
    "milo_approval_threshold_usd": 1.0, # validation demandée avant une étape estimée au-dessus
    "milo_parallel": 2,            # tâches indépendantes lancées en parallèle
    "milo_remote_enabled": False,  # file d'ordres distante (Muse -> Milo), désactivée par défaut
    "milo_remote_bind": "127.0.0.1",    # écoute locale verrouillée, exposée par Tailscale Serve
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


# Réglages des fonctions supprimées en 0.9.0 (sphère, connaissances/chercheur/bibliothèque,
# outils et missions du chat, orchestrateur) : purgés des anciens settings.json au chargement.
OBSOLETE_SETTINGS = (
    "auto_route", "routes", "milo_legacy_auto_route",
    "kb_enabled", "kb_top_k", "kb_graph_auto", "kb_auto_categorize", "kb_require_validation",
    "kb_stale_days", "kb_wikipedia_lang", "kb_auto_links",
    "library_folder", "library_watch", "library_scan_minutes",
    "research_sources", "research_require_validation", "research_on_gap", "research_watch",
    "orchestrator_decompose", "orchestrator_verify", "orchestrator_max_steps",
    "orchestrator_max_calls", "orchestrator_max_seconds",
    "mission_auto_tools", "mission_web_auto", "mission_confirm_plan", "mission_max_steps",
    "mission_max_seconds", "mission_pages", "mission_fix_attempts", "mission_runtime_check", "browser_agent_engine",
)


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
        for obsolete in OBSOLETE_SETTINGS:
            self.data.pop(obsolete, None)
        # 0.9.1 : Google devient le moteur de recherche par défaut. Avant, le défaut
        # DuckDuckGo était enregistré dans settings.json sans qu'aucun réglage visible
        # permette de le choisir : on le remplace une seule fois par Google. Un autre
        # moteur déjà présent (choix manuel) est conservé, et un choix DuckDuckGo fait
        # ensuite dans Réglages > Navigateur ne sera plus jamais écrasé.
        if not self.data.get("browser_search_google_migrated"):
            if self.data.get("browser_search_engine") == "duckduckgo":
                self.data["browser_search_engine"] = "google"
            self.data["browser_search_google_migrated"] = True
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
