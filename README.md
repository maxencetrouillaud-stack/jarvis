# Milo — assistant personnel local (nom interne du code : jarvis)

Milo est un chef d'agents qui tourne sur votre PC, sans consommer de tokens
pour lui-même : il découpe vos projets en tâches, les répartit entre les IA
selon leurs points forts, récupère tous les morceaux et assemble le résultat
final, affiché à droite de l'écran comme un artefact Claude. Le nom interne
du code reste `jarvis` (`jarvis_core/`, données dans `%APPDATA%\Jarvis`) pour
ne rien casser ; tout ce qui se voit s'appelle Milo.

## Installer (une seule fois)

Téléchargez le ZIP du dépôt (bouton vert « Code » → « Download ZIP »),
extrayez-le, puis lancez « Lancer Jarvis » dans le dossier. Si Windows bloque
le fichier, clic droit → Propriétés → case « Débloquer », puis relancez.
Milo s'ouvre dans sa fenêtre ; l'interface locale écoute sur
`http://127.0.0.1:8765/`. Vos données (réglages, clés, mémoire, projets)
vivent dans `%APPDATA%\Jarvis`, séparées du dossier du programme : réinstaller
le programme ne touche jamais aux données.

Au premier démarrage, Milo propose d'abord le modèle local Ollama (gratuit,
hors ligne, tokens illimités sur votre PC). Installez Ollama depuis
ollama.com et téléchargez un modèle adapté à votre machine, par exemple
`qwen3.5:4b`.

## Mises à jour

Dans Milo : Réglages → Mises à jour → « Vérifier maintenant ». Milo compare
sa version au `manifest.json` publié sur `main` et ne télécharge que les
fichiers modifiés, empreintes vérifiées. Si Milo dit « à jour » juste après
une publication, attendez quelques minutes (délai GitHub) et réessayez.

**Numérotation** : Milo passe de la 0.9.3 à la **1.9.3** (choix de Maxence).
Rien d'autre ne change dans cette version : c'est la même application, avec
un numéro en 1.x. Les versions suivantes continueront sur la même suite :
1.9.4, 1.9.5, etc. Une copie installée en 0.9.x voit bien la 1.9.3 comme
une mise à jour (comparaison numérique : 1.9.3 > 0.9.3).

**Pour publier une version** (à ne jamais oublier, sinon les copies
installées concluent « à jour » et ne voient rien) :

1. incrémenter `__version__` dans `jarvis_core/__init__.py` (et la version de
   `package.json`) ;
2. commiter les fichiers ;
3. régénérer le manifeste : `python tools/publish.py --ref <sha du commit> "Notes"` ;
4. commiter `manifest.json`.

## Projet Milo, le chef d'agents (panneau « Projet Milo »)

Vous donnez une idée de projet ; Milo planifie localement (petit modèle
Ollama si disponible, sinon règles), sans token. Il découpe le projet en
tâches typées — code, architecture, revue, images, design, longs documents,
rédaction, recherche — et attribue chaque tâche à l'IA dont c'est le point
fort. Jamais la même tâche envoyée à toutes les IA. Le plan explique chaque
choix en une phrase simple, par exemple « Code → Qwen : son point fort
(9/10), et gratuit. »

- **Fiches points forts/faiblesses** (onglet Modèles, section « Points forts
  des IA ») : Claude, ChatGPT, Gemini, Qwen et le local Ollama, avec notes
  0-10 par type de tâche, vitesse, coût et limites. Modifiables ; bouton
  « Fiches d'origine » pour revenir aux valeurs par défaut.
- **Apprentissage local** : réussites, échecs et vos retours « Bien / Pas
  bien » ajustent la répartition, de façon transparente et réversible
  (bouton « Réinitialiser l'apprentissage local »). Rien ne sort du PC.
- **Niveaux de modèle** : tâche facile → petit modèle économique ; grosse
  tâche → modèle haut de gamme. Milo commence bas, contrôle le résultat
  localement, et ne monte d'un niveau que si c'est insuffisant.
- **Briefs courts** : chaque IA ne reçoit que l'ordre de sa tâche, jamais
  tout l'historique. Estimation avant lancement, plafond par projet (5 $ par
  défaut) et par fournisseur, validation demandée au-dessus de 1 $.
- **Assemblage final** : quand les morceaux reviennent, Milo fabrique un
  seul résultat final dans `resultat/` de l'espace projet (site complet
  assemblé ou document final), affiché par défaut dans le panneau de droite,
  redimensionnable, fermable, plein écran. Les morceaux restent consultables.
  L'aperçu tourne dans une iframe sandboxée sans accès réseau, sans accès au
  jeton de session, aux réglages ni aux clés.
- **Vue globale des projets** : tous les projets, avancement, coût, tâches,
  réponses des IA, fichiers et images, tout regroupé au même endroit.
  Reprise sans refaire les tâches terminées.

### Mode gratuit (activé par défaut)

Le mode Projet n'utilise que le modèle Ollama local, Gemini Helium
(`gemini-helium`) et Qwen gratuit (`qwen-flash`/`qwen-turbo`). Claude et
ChatGPT sont en pause, jamais appelés, budget 0, aucune escalade payante.
Si un agent gratuit échoue (quota, clé absente), Milo replie proprement sur
le suivant, le local en dernier, avec un message clair sur la tâche.
L'abonnement Claude et les crédits API Anthropic sont facturés séparément :
l'abonnement ne couvre pas les appels API.

### Pages IA (semi-automatique)

Navigateur → bouton « Pages IA » : une page ouverte pour Claude, ChatGPT,
Gemini et Qwen (d'autres IA ajoutables par nom + adresse https). Chaque page
a deux boutons : « Ouvrir dans Milo » (navigateur intégré, profil persistant)
et « Ouvrir dans mon navigateur » (votre Chrome/Edge habituel), plus
« Se connecter dans Milo » (0.9.2) : une vraie fenêtre Edge/Chrome visible
s'ouvre sur votre PC avec le profil persistant de Milo, vous vous connectez
vous-même (Milo ne voit pas le mot de passe), puis « J'ai fini : revenir
dans Milo » referme la fenêtre et la session reste dans Milo, réutilisée en
semi-automatique. C'est le chemin recommandé pour Gemini/Google : Google
refuse la connexion dans le navigateur intégré invisible/piloté (« ce
navigateur n'est pas assez sécurisé »). Limite honnête : Google peut quand
même refuser dans la fenêtre visible ; dans ce cas le secours reste
« Ouvrir dans mon navigateur », où vous êtes déjà connecté à Google (le
résultat revient alors par collage). Aucun drapeau furtif ni protection
désactivée : Milo ne cache pas ce qu'il est. Vous vous connectez une fois à chaque compte, la session reste sur
votre PC ; Milo ne voit ni ne stocke aucun mot de passe. Pour chaque tâche, Milo prépare le
prompt exact, vous collez et envoyez vous-même, puis vous collez la réponse
dans Milo : la tâche passe terminée et l'assemblage se met à jour. Sur une
tâche, le chemin principal est Edge (« Envoyer dans Edge » puis
« Récupérer le résultat dans Edge ») ; l'ancien flux navigateur interne est
relégué en secours replié (« Secours : navigateur interne de Milo »), car la
conversation n'y est pas. Aucun envoi automatique dans vos comptes. En mode gratuit,
les pages Claude/ChatGPT permettent d'utiliser vos comptes sans crédits API.

### Connecteur Edge (1.9.4, répartition en 1.9.5, deuxième compte en 1.9.6)

Si vos IA (Gemini, ChatGPT, Claude, Qwen) sont déjà connectées dans votre
Microsoft Edge, l'extension **Milo — connecteur Edge** fait le pont, en
semi-automatique strict. Installation, une seule fois :

1. Dans Edge, ouvrez `edge://extensions` et activez **Mode développeur**
   (en bas à gauche).
2. Cliquez **Charger l'extension décompressée** et choisissez le dossier
   `web\extension` dans le dossier de Milo (il est livré avec les mises à
   jour ; le chemin complet est affiché dans Navigateur → Pages IA →
   « Connecteur Edge »).
3. Dans Milo, Navigateur → Pages IA → « Connecteur Edge » → **Générer le
   jeton d'appairage** (affiché une seule fois).
4. Cliquez l'icône **Milo — connecteur Edge** dans Edge, collez le jeton,
   puis **Enregistrer et tester**. L'état dans Milo doit passer à
   « Connecteur Edge connecté ».

Depuis la 1.9.5, quand le connecteur est connecté, Milo répartit tout seul
selon les points forts, même en mode gratuit (réglage « Utiliser les pages
Edge en mode gratuit », activé par défaut) : architecture et revue → Claude
via Edge, graphismes et rédaction → ChatGPT via Edge, images et longs
documents → Gemini via Edge, code → Qwen via Edge, cadrage simple → modèle
local. Coût API 0 (vos abonnements). Chaque tâche affiche son canal (API ou
Page Edge) et la raison du choix ; sans Edge, repli API gratuite et local.
Après une mise à jour de Milo, rechargez l'extension dans
`edge://extensions` si Milo le demande.

Ensuite, sur une tâche en canal Page Edge : **« Envoyer dans Edge »** ouvre ou
active l'onglet de l'IA dans votre Edge déjà connecté et remplit le prompt
préparé — vous relisez et cliquez vous-même **Envoyer** dans la page de
l'IA, Milo n'envoie jamais rien tout seul (état « en attente de ton clic
Envoyer dans Edge »). Quand la réponse est affichée,
**« Récupérer le résultat dans Edge »** relit le même onglet mémorisé, termine la
tâche, met l'assemblage à jour et relance les tâches dépendantes. Le pont reste sur ce PC
(127.0.0.1 uniquement, jeton d'appairage requis, aucune exposition réseau) ;
l'extension ne connaît que les sites IA connus (Gemini, ChatGPT, Claude,
Qwen) et Milo en local, ne prend ni cookie ni mot de passe, ne lit aucun
autre onglet et n'agit que sur vos clics dans Milo. Si l'extension est
absente ou non appairée, Milo le dit en français simple et le copier/coller
reste disponible. Limite honnête : les pages des IA changent parfois ; si un
bouton ne trouve plus la zone de saisie ou la réponse, utilisez le
copier/coller en attendant un correctif des sélecteurs.

#### Deuxième compte pour une même IA (1.9.6)

Plus de tokens sur votre compte principal ? Vous pouvez brancher un deuxième
compte, par exemple un compte Claude gratuit secondaire, et choisir en un
clic. La répartition choisit toujours l'IA selon ses points forts ; le compte
reste votre choix manuel, sans aucune bascule automatique cachée. Chaque
compte vit dans un profil Edge distinct :

1. Dans Edge, cliquez l'icône profil en haut, puis **Ajouter un profil**.
2. Dans ce nouveau profil, connectez-vous à votre compte secondaire.
3. Toujours dans ce profil, installez l'extension Milo (`edge://extensions`
   → Mode développeur → Charger l'extension décompressée → dossier
   `web\extension`), cliquez son icône, écrivez le nom du profil
   (ex. « Claude secondaire »), collez le même jeton d'appairage, puis
   **Enregistrer et tester**.
4. Dans Milo, Navigateur → Pages IA → « Comptes par IA » : ajoutez le compte
   « Claude secondaire » et reliez-le à ce profil Edge. L'état de connexion
   s'affiche par compte ; les noms sont modifiables.

Ensuite, sur une tâche Claude en canal Page Edge, deux boutons apparaissent :
**« Claude principal »** et **« Claude secondaire »**. Cliquez celui que vous
voulez : Milo remplit le prompt dans le bon profil Edge, vous cliquez
vous-même Envoyer, puis « Récupérer le résultat dans Edge » relit le même profil et le
même onglet. Si le profil est fermé ou pas encore relié, Milo le dit en
français simple et le copier/coller reste disponible.

### Importer un projet commencé

Projet Milo → « Importer un projet commencé » : collez le code d'un artefact
Claude, importez un fichier ou un ZIP local, ou donnez l'adresse d'un dépôt
GitHub public (dépôt privé : téléchargez son ZIP depuis GitHub et importez-le
comme fichier). Milo analyse localement ce qui existe, résume l'état en
français simple (`ETAT-DU-PROJET.md`), propose les prochaines tâches et les
répartit selon les points forts. Aucune lecture automatique de votre compte
Claude : c'est vous qui apportez le projet.

### Agents planifiés

Projet Milo → « Agents planifiés » : créez un agent (nom, horaire ou
fréquence, action préparée) — ouvrir une page, préparer un prompt, lancer un
projet Milo, vous rappeler, ou préparer une action de jeu (par exemple
l'ouverture de packs). Journal des exécutions, pause et suppression. Pour
une action dans un compte ou un jeu, Milo prépare et demande votre
confirmation ; il ne clique jamais à votre place et ne dépense rien.

### Accès distant (Muse → Milo) et Milo mobile (1.9.7, réponses longues en 1.9.8)

Réglages → « Accès distant (Muse → Milo) » : activez, générez le jeton
(affiché une seule fois, à coller uniquement dans le formulaire sécurisé de
Muse, jamais dans le chat), redémarrez Milo, puis lancez une fois sur le PC
`tailscale serve --bg 8766`. Milo écoute uniquement sur 127.0.0.1, port
8766 ; Tailscale fait le pont, rien n'est exposé sur Internet. Endpoints :
`GET /milo/health`, `GET /milo/mobile/` (coquille PWA), `GET/POST
`/milo/orders`, `GET /milo/orders/<id>`, `POST /milo/orders/<id>/chat`,
Bearer exigé pour les ordres. Le PC doit être allumé et Milo lancé.

#### Milo mobile : parler à Milo depuis ton téléphone

Réglages → « Accès distant » → « Milo mobile » pour la notice pas à pas.
En résumé : Tailscale sur le téléphone avec le même compte, ouvrir
`https://<nom-du-pc>.tail….ts.net/milo/mobile/`, coller le jeton une seule
fois (stocké uniquement sur le téléphone, jamais dans l'adresse), puis
« Ajouter à l'écran d'accueil ». Chat simple en français : bulles, dictée
au micro si le navigateur la permet (sinon micro du clavier), statut en
direct, résultat final lisible, historique des ordres envoyés depuis le
mobile, lecture vocale des réponses en option. Pas d'appel vocal temps
réel en v1. Garde d'hôte/origine : local et `*.ts.net` uniquement, rien
d'exposé sur Internet, l'interface locale (8765) n'est jamais servie.

Depuis la 1.9.8, les réponses récupérées dans Edge sont gardées entières
(plafond énorme de 1 000 000 de caractères, jamais atteint en usage
normal, longueur annoncée dans le statut distant). Une réponse encore
plus longue est refusée avec le message
« réponse trop longue, coupée » au lieu d'être tronquée en silence, et un
HTML incomplet (pas de `</html>`) est signalé dans le résultat final au
lieu d'être présenté comme un site jouable. Après la mise à jour,
rechargez l'extension dans `edge://extensions`.

**Mettre une IA en pause (1.9.8)** : plus de tokens Claude ? Dans
Modèles, activez « Mettre Claude en pause » (idem ChatGPT, Gemini,
Qwen) : Milo ne lui donne plus aucune tâche, ni API ni page Edge, et le
cadrage/la revue partent vers le modèle local ou la meilleure IA
gratuite. Désactivez quand les tokens reviennent. Écrire « sans
Claude » ou « pas de tokens Claude » dans l'idée d'un projet l'exclut
aussi, juste pour ce projet.

**Jeu qui ne se lance pas (1.9.8)** : le site final est le HTML complet
de la tâche code, seul et intact ; les textes des autres IA vivent à
côté dans `resultat/morceaux.md`, jamais mélangés à la page du jeu.
Milo contrôle la page (</html>, JavaScript inline équilibré, scripts
externes autorisés seulement depuis cdnjs/jsDelivr/unpkg) : si elle est
cassée, il le dit clairement et propose « Réparer », qui renvoie le
code à l'IA code pour correction, au lieu d'un aperçu blanc.

**Bouton du jeu sans effet (1.9.9)** : beaucoup de jeux générés lisent
`localStorage` dès le démarrage ; dans l'aperçu isolé de Milo, cet accès
était refusé et tout le script s'arrêtait avant les boutons. Milo injecte
maintenant un stockage en mémoire de remplacement (localStorage,
sessionStorage, cookies) avant le code du jeu : le bouton Jouer répond, le
record est gardé le temps de l'aperçu, sans affaiblir l'isolation.

**Correctifs d'audit (1.9.11)** : mode gratuit étanche (chat et mémoire
n'appellent plus Claude en pause), résultat final = tâche la plus récente,
Edge ne récupère jamais avant ton envoi manuel ni dans le mauvais profil,
aperçu qui se recharge quand le résultat change, Milo ne s'arrête plus
fenêtre fermée pendant un travail, mobile qui signale ses erreurs sans
garder un mauvais jeton, sauvegardes et mises à jour sans perte silencieuse.

**Milo répare tout seul (1.9.10)** : si la page finale est cassée (ex.
faute de frappe `RYON` au lieu de `RAYON` dans un jeu, écran bleu), Milo
essaie d'abord de corriger en local, sans redonner le code aux IA
externes : détection statique des identifiants non définis proches d'un
nom défini, correction par règles, puis modèle local Ollama si besoin
(boucle bornée, re-validation). Il dit ce qu'il a réparé en français
simple. Seulement si ça ne suffit pas, « Réparer » renvoie le code à
l'IA code via Edge. Les erreurs JavaScript de l'aperçu sont aussi
remontées et affichées dans Milo au lieu d'un écran silencieux. Les
toutes petites réparations demandées dans le chat du projet (ex.
« RYON→RAYON ») sont aussi faites localement, sans créer de tâches
pour les IA.

## Chat, voix et mémoire

- **Choix manuels simplifiés** : dans les listes de modèles, uniquement votre
  Ollama local en principal et Gemini Helium seul en secours. Claude, GPT,
  Qwen et les autres Gemini restent en coulisses pour le mode Projet, avec
  leurs cartes de clés dans l'onglet Modèles.
- **Voix** : mot-clé « Milo », conversation vocale, réponses lues à voix
  haute. Réglages dans Paramètres.
- **Mémoire personnelle** : souvenirs ajoutés, édités, supprimés et
  récupérables ; propositions de mise à jour à valider ; habitudes observées
  et emplacement des données dans Paramètres.
- **Recherche** Ctrl+K : mémoire et conversations.
- **Chat simple** : Ollama local, Gemini Helium en secours, mémoire personnelle
  en contexte, réflexion approfondie facultative (plan + vérification). Plus
  d'outils ni de missions depuis la conversation.

## Navigateur internet

Onglet Navigateur : vraie navigation (adresse, précédent/suivant, recharger),
moteur Chromium via Edge/Chrome déjà présents sur le PC. L'état affiché est
honnête : « installé mais pas encore vérifié » tant qu'un lancement réel n'a
pas réussi ; bouton « Tester le navigateur » dans Réglages → Navigateur pour
le prouver en ouvrant une vraie page. Le mode Lecture reste un filet de
sécurité, annoncé clairement quand il prend le relais. À ne pas confondre
avec l'aperçu des sites fabriqués (panneau de droite, sans internet).
Recherche tapée dans la barre d'adresse : **Google par défaut** en mode
Chromium (0.9.1 ; moteur changeable dans Réglages → Navigateur, DuckDuckGo
reste en option) ; Wikipédia uniquement en mode Lecture, sans clé ni token.
Les Pages IA s'ouvrent d'abord dans le navigateur habituel du PC
(« Ouvrir dans mon navigateur », Edge déjà connecté aux IA : Milo ne prend
ni cookies ni mots de passe, ne pilote pas cet Edge en cachette, il prépare
le prompt et le résultat est collé dans Milo), ou comme onglets Chromium de
Milo, ou fenêtre visible de connexion « Se connecter dans Milo » avec le
profil séparé de Milo. Le navigateur piloté utilise Edge/Chrome déjà
installé sur le PC : aucun téléchargement de Chromium sous Windows.
Certificats HTTPS (0.9.3) : vérification toujours activée, magasin du
système (truststore si installé) complété par les racines publiques livrées
dans `jarvis_core/cacert.pem`, pour les PC où Python ne trouvait aucune
autorité racine (« unable to get local issuer certificate »).

## Artefacts, images, anciens projets

Plus d'onglets autonomes Images/Artefacts : ce sont des services internes.
Le visualiseur d'artefact existe dans le Chat et dans Projet Milo (versions,
export, modification), et les images générées s'affichent là où elles sont
produites (génération via ComfyUI local, Cloudflare gratuit ou Gemini payant,
réglages dans Paramètres). Les **anciens Projets** (conversations, artefacts,
images et notes rattachés) sont conservés tels quels, distincts de Projet
Milo, le chef d'agents.

## Grand nettoyage 0.9.0

Supprimés du backend : la sphère 3D ; les Connaissances, le Chercheur et la
Bibliothèque (import documentaire, graphe, veille, recherche sourcée
HAL/OpenAlex/arXiv/Brave) ; les outils et missions du chat et
l'orchestrateur (décomposition en étapes). Le chat ne consulte plus aucune
base documentaire et aucun token n'est requis pour ces anciennes fonctions ;
leurs réglages (`kb_*`, `research_*`, `library_*`, `orchestrator_*`,
`mission_*`) sont purgés des anciens `settings.json`.

**`knowledge.db` est conservé sur le disque, intact mais inaccessible** :
Milo ne l'ouvre plus, ne l'efface pas et la restauration d'une sauvegarde ne
le remplace jamais. Les sauvegardes le copient tel quel s'il existe, pour ne
rien perdre. Les données des anciens Projets et les anciennes missions
enregistrées dans `jarvis.db` sont elles aussi conservées, sans être
affichées.

## Modèles et clés API

Onglet Modèles : une carte par fournisseur (Ollama local, Gemini, Qwen,
Claude, ChatGPT), clé API chiffrée par Windows DPAPI, « Enregistrer et
tester ». Qwen passe par Alibaba Cloud Model Studio, région Singapour
(`https://dashscope-intl.aliyuncs.com/compatible-mode/v1`, clé Model Studio
de cette région, commencez par `qwen-flash`). Ne collez jamais une clé dans
un chat ou dans GitHub : uniquement dans la carte du fournisseur.

## Données et sauvegardes

Tout est local, dans `%APPDATA%\Jarvis` : base, réglages, clés chiffrées,
fichiers, et `milo_projects/` (projets, résultats, imports, journal) — plus,
le cas échéant, l'ancien `knowledge.db` conservé intact (voir ci-dessus). Les sauvegardes (Paramètres → Sauvegardes, automatique une fois par
jour) incluent tout cela, projets Milo compris ; la restauration remplace
l'état par celui de la sauvegarde, après une sauvegarde de sécurité de
l'état actuel. Les anciennes sauvegardes sans `milo_projects/` ne touchent
pas aux projets existants.

## Tests

Suites automatisées, sans clé ni réseau externe (fournisseurs simulés) :

```text
python -m unittest tests.test_milo tests.test_core tests.test_brain tests.test_studio tests.test_voice_apps tests.test_update
```

L'interface se recompile avec esbuild (`npm run build`, produit `web/app.js`).
Non testable hors Windows : DPAPI, voix Windows, lancement réel d'Edge,
connexion réelle aux comptes des pages IA.

## Organisation

- `jarvis_core/` : le moteur (cerveau du chat, mémoire, Milo chef d'agents,
  navigateur, artefacts/images internes, sauvegardes, mises à jour).
- `ui/` : l'interface React/TypeScript, compilée dans `web/app.js`.
- `tests/` : les suites automatisées.
- `tools/publish.py` : régénère `manifest.json` pour publier une version.
- `install.py` / `install.ps1` : installation Windows.
