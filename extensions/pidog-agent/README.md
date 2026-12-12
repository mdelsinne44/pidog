# PiDog Assistant

Extension agent (CLI + voix) du PiDog. Deux canaux, un seul chien.

## Architecture

```
pidog.service      daemon unique : GPIO, socket /tmp/pidog.sock, RPC
   ├── agent cli      terminal / SSH : agent à outils, réponses techniques
   └── agent stream   voix : Vosk (veille) → LLM → Piper → JBL
memory.py          mémoire locale SQLite + FTS5 (RAG lexical)
tools.py           23 outils partagés (function calling)
vision.py          capture caméra + description (modèles vision gratuits)
faces.py           reconnaissance faciale locale (YuNet + SFace, OpenCV)
tests/             non-régression : directions de tête, shell, exécution de code
pidog_prompt.py    prompts partagés : voice_prompt() / cli_prompt()
pidog-monitor      health-check systemd (oneshot + timer 15 min)
```

- Un seul propriétaire du matériel : le daemon `pidog start`. Le CLI et le
  stream ne créent jamais de `Pidog()` local, ils passent par RPC.
- `pidog status` → état ; `pidog stop` → arrêt (chien couché, GPIO libéré).

## CLI — agent de dev

`pidog agent cli` (ou `python3 cli/agent_cli.py`).

Le CLI n'est plus un chat à protocole texte : il appelle de vrais **outils**
(function calling Groq) et boucle observer → agir → vérifier (6 tours max).

| Outil | Usage |
|---|---|
| `robot_action` | posture, tête, LED, queue, patte, marche, sons, tension |
| `robot_state` | daemon, tension, audio/réseau/Bluetooth |
| `robot_actions` | catalogue et paramètres |
| `memory_search` / `memory_add` / `memory_forget` | mémoire persistante |
| `sys_info` | uptime, charge, RAM, disque, température, throttling |
| `sys_services` / `sys_logs` | états et journaux systemd (whitelist) |
| `service_ctl` | start/stop/restart — **seulement sur demande explicite** |
| `shell` | commandes dans `~/pidog` (pipes/`&&` acceptés, destructif refusé) |
| `run_python` | écrit et exécute un script Python (timeout 30 s) |
| `write_file` | crée/remplace un fichier sous `~/pidog` |
| `web_search` | recherche DuckDuckGo (titres, URLs, extraits) |
| `fetch_url` | lit une page http(s) (Wikipédia via API REST) |
| `weather`, `media`, `self_info` | météo, Kodi/RetroPie/TV/radio, auto-description |
| `robot_vision` | capture caméra + description de la scène (**robot actif requis**) + visages connus |
| `robot_faces` | reconnaissance faciale locale : qui est là, lister, enrôler, oublier |

### Vision (`robot_vision`)

Le CLI et la voix peuvent « regarder » par la caméra CSI (OV5647) et décrire
la scène. Le pipeline (`vision.py`) capture **une** photo puis l'envoie à une
chaîne de modèles multimodaux **gratuits**, avec bascule automatique si l'un
est saturé :

```
openrouter:nvidia/nemotron-3.5-super-vl:free
  → gemini:gemini-3.5-flash-lite
  → openrouter:dots-studio/dots-3-note-preview:free
  → gemini:gemini-3.8-flash
  → openrouter:google/gemma-4-31b-it:free
```

- **Robot actif obligatoire** : tant que le daemon (`pidog start`) n'est pas
  prêt, l'outil refuse et l'agent répond que le robot doit être réveillé.
- Chaîne surchargeable : `PIDOG_VISION_MODELS` (format `provider:model,…`).
- Réglages : `PIDOG_VISION_WIDTH/HEIGHT/QUALITY`, `PIDOG_VISION_MAX_TOKENS`.
- Groq n'expose aujourd'hui aucun modèle vision : le chemin `groq:…` existe
  pour le jour où il en proposera un.

Test manuel (hors agent) : `python3 vision.py "que vois-tu ?"` (ajouter
`--no-robot` pour tester la capture sans daemon).

### Reconnaissance faciale (`robot_faces`)

PiDog reconnaît les personnes qu'on lui a présentées, **entièrement en local** :
aucune photo ni empreinte ne part vers un fournisseur cloud. Deux modèles
ONNX d'OpenCV Zoo font le travail sur le Pi 4 :

- **YuNet** (`face_detection_yunet_2023mar.onnx`, ~230 Ko) : détection ;
- **SFace** (`face_recognition_sface_2021dec.onnx`, ~37 Mo) : empreinte de
  128 nombres, comparée en similarité cosinus.

Prérequis Pi : `opencv-python` ≥ 4.5.4 (API `FaceDetectorYN` /
`FaceRecognizerSF`) et `numpy` — déjà présents ici (OpenCV 4.10).

La galerie est dans `~/pidog/data/faces.db` (SQLite, déjà exclu de git). On ne
stocke **que des vecteurs**, jamais les photos : une capture est analysée en
mémoire puis supprimée.

Le coût est maîtrisé : YuNet seul (~230 Ko) est chargé pour détecter, et SFace
(37 Mo) n'est chargé **que si un visage est réellement présent**. La galerie est
gardée en mémoire, invalidée automatiquement quand la base change (enrôlement
depuis un autre processus, oubli, renommage).

```bash
python3 faces.py download          # modèles ONNX (une fois, ~37 Mo)
python3 faces.py doctor            # diagnostic : OpenCV, modèles, caméra, base
python3 faces.py enroll camille     # 4 photos via la caméra, poses guidées
python3 faces.py import            # visages_connus/<prénom>/*.jpg
python3 faces.py who               # qui est devant le chien ?
python3 faces.py list              # personnes et nombre d'empreintes
python3 faces.py forget camille     # retire une personne
python3 faces.py purge --yes       # vide toute la galerie (consentement)
```

Enrôlement depuis des photos existantes (téléphone, appareil), une personne par
dossier :

```bash
python3 faces.py enroll camille --from ~/photos/camille --replace
# ou, en une commande, pour tout le foyer :
#   ~/pidog/visages_connus/Camille/*.jpg
#   ~/pidog/visages_connus/Alice/*.jpg
python3 faces.py import --replace
```

- **Robot actif obligatoire** pour la capture caméra (`pidog start`) ;
  `--image photo.jpg` analyse un fichier sans daemon.
- Une photo d'enrôlement doit contenir **une seule personne**, un visage d'au
  moins `PIDOG_FACE_MIN_PX` (70 px), **net** (netteté ≥
  `PIDOG_FACE_MIN_SHARPNESS`, 12) et **correctement exposé**
  (`PIDOG_FACE_MIN_BRIGHTNESS` / `MAX_BRIGHTNESS`). Les photos refusées sont
  listées avec la raison : mieux vaut 3 bonnes empreintes que 10 floues.
- Seuil : `PIDOG_FACE_THRESHOLD` (défaut `0,40` ; SFace documente `0,363`).
  Plus haut = moins de faux positifs. Le score et la marge sont renvoyés pour
  que l'agent reste prudent.
- Les images sont réduites à `PIDOG_FACE_MAX_SIDE` (défaut 1024 px) avant
  analyse : la capture par défaut fait déjà 1024×768, donc aucune perte en
  usage normal, mais une photo 12 Mpx ne coûte pas 12 Mpx de RAM.
- `robot_vision` intègre le résultat : le champ `people` contient les noms
  fiables, et le prompt cloud les reçoit pour ne pas deviner l'identité.
- `robot_faces action=enroll|forget` exige `explicit=true` : le LLM ne peut
  pas enregistrer ou supprimer quelqu'un de lui-même.
- Vie privée : les photos de référence restent dans `visages_connus/` (à
  ajouter à `.gitignore`), la base ne contient que des vecteurs, et `purge`
  efface tout.
- `robot_vision` intègre le résultat : le champ `people` contient les noms
  fiables, et le prompt cloud les reçoit pour ne pas deviner l'identité.
- `robot_faces action=enroll|forget` exige `explicit=true` : le LLM ne peut
  pas enregistrer ou supprimer quelqu'un de lui-même.

Test manuel : `python3 faces.py who --no-robot --image photo.jpg` (ajouter
`--json` pour la sortie brute).

Commandes de session : `/state /actions /mem <q> /web <q> /run <code>
/remember k = v /forget <clé> /stats /model [nom] /who /faces /reset /debug
/quit`.

### Modes `shell` (`PIDOG_SHELL_MODE`)

| Mode | Comportement |
|---|---|
| `readonly` | liste blanche historique, pas de `|`, `>`, `$` |
| `workspace` *(défaut)* | `bash -lc` dans `~/pidog` : pipes, `&&`, redirections ; `sudo`, `reboot`, `mkfs`, `rm -rf /`, `systemctl stop`… refusés |
| `full` | aucune vérification (assumé) |
| `off` | aucun accès shell/code |

`run_python` et `write_file` respectent `PIDOG_WORKSPACE` (défaut `~/pidog`).

### Directions de tête

Convention unique, vérifiée et testée (`tests/test_head_directions.py`) :

- `turn_head_left` / `look_left` → **yaw positif** (gauche du chien)
- `turn_head_right` / `look_right` → **yaw négatif** (droite)
- `tilt_left` / `tilt_right` → roll négatif / positif
- `head_up` / `head_down` → pitch positif / négatif (jamais du roll)

Les rotations horizontales passent par `head_move_raw([yaw, 0, 0])` : lacet
pur, sans mélange roll/pitch, donc plus de tête qui « penche » en tournant.

Options :

```bash
pidog agent cli --debug            # trace LLM + outils (cli/debug_trace.log)
pidog agent cli --no-stream        # réponse en un bloc (diagnostic)
pidog agent cli --model openai/gpt-oss-20b
```

## Mémoire (RAG)

`~/pidog/data/memory.db` (local, jamais sur le mount rclone).

- Table `memory` + index FTS5 (`unicode61 remove_diacritics 2`), triggers de
  synchronisation.
- `memory_search()` = BM25 + correspondance exacte + récence + importance.
- `memory_context()` = bloc borné (1100 car.) injecté dans le prompt ; le
  reste est récupéré à la demande par l'outil `memory_search`.
- Les dates relatives sont figées à l'écriture : « demain » → « demain
  (2026-11-04) ». Un fait ne devient donc pas faux le lendemain.
- Ménage : `python3 memory.py cleanup` (bruit + quasi-doublons),
  `python3 memory.py prune` (entrées anciennes non utilisées).
- Export JSON plat vers `~/GoogleDrive/memory-export.json` (pas de SQLite sur
  le mount FUSE).

## Modèles et quotas

`.env` :

```
LLM_MODEL_CLI=openai/gpt-oss-120b     # profondeur (réponses techniques)
LLM_MODEL_VOICE=qwen/qwen3.8-27b      # latence (~0,4 s)
LLM_FALLBACKS=openai/gpt-oss-20b      # repli automatique
PIDOG_MAX_TOKENS=800
PIDOG_MAX_TOOL_CHARS=1200
PIDOG_REASONING_EFFORT=low            # gpt-oss : coupe le « reasoning »
```

Groq gratuit = 8 000 TPM **par modèle**. Le CLI attend le délai annoncé et
réessaie (2×), puis bascule sur le modèle de repli. `reasoning_effort=low` est
indispensable sur gpt-oss : sans lui, le budget de sortie part en réflexion et
la réponse revient vide.

## Voix

`pidog agent stream` (ou `--voice-only` sans robot).

- Veille « PiDog » 100 % locale (Vosk) ; 2 claps possibles.
- `STT_BACKEND=auto|groq|vosk` — Whisper Groq pour la phrase de commande,
  repli Vosk.
- TTS Piper local `fr_FR` ; lecture JBL Flip 4 (HFP).
- Les balises d'humeur (`[JOIE]`, `[CALME]`, …) pilotent tête, queue, posture,
  LED et prosodie ; elles ne sont jamais prononcées.
- Une action s'écrit dans un bloc `<<<CODE>>>`, retiré du texte parlé.
- Routage local strict : le volume exige « volume » **et** une direction ;
  la météo exige « météo » ou « quel temps » ; la conversation ne se ferme que
  sur une vraie formule de congé.

## Monitor

`extensions/pidog-monitor/` — oneshot + timer, voir son README.
`systemctl show pidog-monitor -p NRestarts` doit rester à **0**.

## Installation

```bash
cp .env.example .env      # ou créer .env : GROQ_KEY, VOICE, VOSK_MODEL_DIR, PIPER_BIN
pip install -r requirements.txt
python3 memory.py         # crée/migre la base
```

Hors repo : `~/robot_guardian.py` (optionnel, chargé si présent).
