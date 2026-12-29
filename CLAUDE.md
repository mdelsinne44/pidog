# CLAUDE.md — PiDog

Fork personnel de la bibliothèque SunFounder `pidog` (robot chien sur Raspberry Pi 4 + Robot HAT),
étendu en « chien vivant » : daemon unique, agent vocal/CLI à LLM, veille au double clap, monitor.
Langue du projet : **français** (code commenté, docs, messages de commit).

## ⭐ La règle d'or

> **Simple, optimisé, performant, efficace — et anonyme.**
> Le meilleur ajout est celui qui fait le travail avec le moins de code, de mémoire et de processeur.

Elle passe avant toute autre considération. Avant chaque ajout ou modification, les cinq réponses doivent être « oui » :

1. **Simple** : est-ce la solution la plus courte qui marche ? Pas d'option, de couche ni de fichier « au cas où » ; retirer vaut mieux qu'ajouter.
2. **Optimisé** : est-ce que rien ne tourne pour rien ? Pas d'attente active ni de service de plus sans vrai besoin.
   Au repos (sieste, sommeil), presque rien ne tourne.
3. **Performant** : le Pi (Pi 4, 2 Go, **sans ventilateur**) reste-t-il léger et froid ? Mesurer **avant et après** : `top`, `free -h`,
   `vcgencmd measure_temp`, `vcgencmd get_throttled`. Viser moins de 70 °C (bridage à 80 °C) ; si ça chauffe ou si la mémoire
   sature, simplifier ou renoncer. Travaux lourds : un seul à la fois, avec `nice`, jamais pendant un jeu ou un film.
4. **Efficace** : le besoin réel est-il rempli, et vérifié en vrai plutôt que supposé ?
5. **Anonyme** (ce dépôt est **PUBLIC**) : rien ne désigne-t-il l'utilisateur, sa maison ou ses appareils ? Jamais de prénom, ville,
   identifiant, adresse `*.ts.net`, IP, SSID, adresse MAC ou capture caméra, ni dans un fichier suivi, ni dans un message de commit :
   que des exemples fictifs. Relire `git diff` sous cet angle avant chaque commit. Un push est définitif. Les vrais détails vont dans `CLAUDE.local.md` (jamais commité).

Même exigence pour GitHub : seulement nos fichiers, réglages et patches ; jamais le code des autres (noter dépôt et version),
ni binaires, ni gros fichiers.

## Accès et environnement

- **Première chose à vérifier : où tourne la session** (`hostname`). Sur `raspberrypi`, on est déjà sur le Pi :
  lancer les commandes directement, sans SSH ; les points SMB / Windows ci-dessous ne s'appliquent pas.
- Sinon, le dépôt est édité depuis Windows via le partage SMB `\\raspberrypi\<utilisateur>\pidog`
  (= `~/pidog` sur le Pi).
- **Exécuter / tester sur le Pi en SSH** : `ssh <utilisateur>@raspberrypi` (authentification par clé ;
  en non-interactif : `ssh -o BatchMode=yes <utilisateur>@raspberrypi '<commande>'`).
- Windows ne peut pas importer `pidog/service.py` (`fcntl`) ni le matériel : tout test réel se fait sur le Pi
  avec `python3`.
- `sudo` : prévenir avant toute action système (service, `/etc`) ; s'il demande un mot de passe, le demander à l'utilisateur,
  ne jamais l'écrire nulle part.
- Ce dépôt ne concerne **que le robot chien**. Même machine, autres dépôts : Kodi = `~/kodi`, jeux et base système du Pi = `~/RetroPie` ;
  lire leur `CLAUDE.md` avant d'y toucher. La sortie audio est commune : un changement de son d'un côté se vérifie des autres.
- **Écrire via le partage SMB fait perdre le bit exécutable** (ex. `bin/pidog` → « Permission denied »).
  Après modification d'un script, restaurer sur le Pi : `git ls-files -s` montre les `100755`, puis `chmod +x`.
- Git depuis Windows : ajouter `-c safe.directory='*'` (propriétaire du partage différent).
- Remotes : `origin` (fork) et `upstream` (sunfounder/pidog). Branche de travail : `master`.

## Architecture

```
bin/pidog                         CLI unique : start [--wake --stream --look DEG] | wake | sleep | stop | status | agent cli|stream
pidog/                            lib SunFounder (pidog.py, walk/trot, sh3001, rgb_strip…) + ajouts :
  service.py                      DogService : lock /tmp/pidog.lock, socket JSON /tmp/pidog.sock, proxy RPC
  media_audio.py                  « le Pi joue-t-il du son ? » (oreilles, claps) + volume des sons du chien
  wake.py, greeting.py            séquence de réveil et annonce vocale (heure, météo, éphéméride)
  robot_actions.py                ACTION_CATALOG / RobotActions
extensions/pidog-agent/           agent LLM : cli/agent_cli.py (texte, function calling), stream/agent_stream.py (voix)
  tools.py, llm_providers.py      outils partagés + fournisseurs (Groq, OpenRouter, Gemini, local) avec replis
  personal.py                     prénom, ville, enceinte : lus dans .env, jamais écrits dans le code
  memory.py                       mémoire SQLite + FTS5 (data/memory.db)
  vision.py, faces.py             caméra + description cloud ; reconnaissance faciale 100 % locale (data/faces.db)
  voice.py, stt.py                Piper TTS, Vosk/Whisper STT
  pidog_service_daemon.py         point d'entrée du daemon (lancé par `pidog start` ou pidog.service)
extensions/pidog-sound/           service de veille : écoute le double clap (SPI0 + GPIO6) → `pidog start --wake --stream`
extensions/pidog-camera/           flux caméra web (port 9000, mot de passe, Tailscale) ; réglages réels dans CLAUDE.local.md
extensions/pidog-monitor/         health-check systemd (oneshot + timer 15 min), réparations en whitelist
extensions/pidog-servo-release/    relâche les servos au boot (copie du ~/pidog-servo-release.py installé)
examples/, basic_examples/, test/ exemples et tests matériels SunFounder d'origine
```

Docs détaillées : [extensions/pidog-agent/README.md](extensions/pidog-agent/README.md),
[extensions/pidog-sound/README.md](extensions/pidog-sound/README.md),
[extensions/pidog-monitor/README.md](extensions/pidog-monitor/README.md),
[extensions/pidog-agent/COMMANDES.md](extensions/pidog-agent/COMMANDES.md).

## Règles impératives

### Un seul propriétaire du matériel
- **Un seul `Pidog()` existe : celui du daemon.** CLI, stream, vision, monitor, scripts : clients RPC via
  `pidog.get_pidog()` / `my_dog()`. Ne jamais instancier `Pidog()` ni toucher au GPIO ailleurs.
- `pidog-sound` n'instancie jamais `Pidog()` et doit libérer SPI, GPIO6 **et** la pin factory gpiozero
  avant de lancer le daemon (sinon « GPIO busy »).
- Les appels RPC sont **sérialisés** : toute chorégraphie à mouvements simultanés (tête + pattes + LED + sons)
  doit tourner **dans le daemon**, pas enchaînée depuis un client.

### Comportement du chien
- **Le chien ne change jamais de posture de lui-même** (émotions, radio, démarrage de l'agent, réponse LLM) :
  stand/sit/lie uniquement sur ordre explicite.
- Cycle : éveillé → **sieste** après 10 min sans interaction (couché, servos relâchés PWM 0, daemon + voix actifs,
  réveil par « PiDog ») → **sommeil profond** après 6 h (`pidog stop`, tout relâché, réveil par double clap).
- `ping`, `status` et lectures capteurs ne doivent pas réinitialiser le minuteur d'activité.
- Tremblement de tête = servo qui porte la tête lourde : couper le PWM tête/queue au repos, en attendant la fin
  réelle des mouvements (`head_busy`).
- Assis, la tête ne regarde jamais le plafond (compensation pitch -30).
- Directions de tête (testées, `tests/test_head_directions.py`) : gauche = yaw **positif**, droite = yaw négatif ;
  rotations horizontales via `head_move_raw([yaw, 0, 0])`.

- **Il n'entend pas ce que le Pi joue** : le capteur TR16F064B ne donne qu'un angle, pas le son, donc aucune annulation
  d'écho possible. Tant que Kodi, un jeu ou une radio joue (`media_audio.media_source()`), le daemon ignore les sons et
  `pidog-sound` ignore les doubles claps. Conséquence voulue : **pas de réveil au clap pendant la musique**
  (mettre en pause, ou `pidog wake`).

### Audio (Pi, Kodi, récepteur Bluetooth)
- Pile : PipeWire + WirePlumber (services **utilisateur**). Tout passe par PipeWire : jouer avec `paplay`, jamais `aplay`
  (il prend la carte HDMI en direct et échoue si Kodi joue).
- **Volumes** : sons et voix du chien **80 %** (`PIDOG_SOUND_VOLUME`), Kodi **80 %**, sorties (HDMI, BT) **100 %** ;
  l'écoute se règle à la télécommande de la TV ou à l'ampli, pas dans Linux.
  Le réglage est sur le flux (« PiDog » dans `pactl list sink-inputs`), donc identique en HDMI et en BT.
- **HDMI = sortie par défaut, toujours**, même récepteur BT connecté :
  `~/.config/wireplumber/wireplumber.conf.d/50-hdmi-par-defaut.conf` (priorité du BT sous le HDMI). Ne pas faire
  `wpctl set-default` sur le BT : WirePlumber s'en souvient.
- Écouter Kodi sur le récepteur BT : tuile « Sortie son » de Kodi, voir `~/kodi/CLAUDE.md`.
- Récepteur : « Logitech BT Adapter » (couplé, `trusted`, adresse dans `CLAUDE.local.md`), connexion tentée au boot par
  `bt-audio-connect.service`. Éteint = « Host is down », normal. Micro / enceinte : JBL Flip 4 (`PIDOG_FLIP_ADDR`)
  (découplée au 29/12 : pas de micro, donc pas de dialogue vocal ; un micro USB est prévu).
- **Ne jamais ouvrir / interroger la liste des périphériques audio de Kodi** (`Settings.GetSettings`, Système > Audio)
  pendant qu'une sortie apparaît ou disparaît : Kodi 21 se bloque définitivement.
- Le mixeur pygame du daemon reste ouvert en permanence : garder `pre_init(48000, -16, 2, 4096)` avant `Music()`. Un petit
  tampon impose des blocs de 5,8 ms à toute la machine → micro-coupures dans Kodi (≈ 170 erreurs/s mesurées).
- Diagnostic : `pw-top -b -n 2` (QUANT ≥ 512, colonne ERR stable), `wpctl status`, `pactl list sink-inputs`.

### Alimentation (le Pi est alimenté par la batterie du Robot HAT)
- Alimenter tous les servos d'un coup = sous-tension → Pi figé puis reboot. Garder l'**init officielle
  un-par-un** et réactiver les pattes une à une après une sieste.
- Ne jamais lancer un travail CPU lourd (chargement Piper ≈ 10 s, etc.) pendant un grand mouvement de pattes.
- Vérifier : `journalctl -k -b | grep -i undervoltage`, `vcgencmd get_throttled`.
- Réveil : l'étirement à vitesse 40-55 faisait chuter la tension (corrigé le 29/12/2026 : `PIDOG_WAKE_LEGS_SPEED=25` et pauses
  entre les paliers, dans `RobotActions.wake_up`). Ne pas remonter la vitesse sans mesurer : bit 0 de `vcgencmd get_throttled`,
  relevé en boucle pendant le mouvement, sur au moins 5 essais (la chute est intermittente).
- Canaux des pattes (haut / bas) : avant gauche 2 / 3, avant droite 7 / 8, arrière gauche 0 / 1, arrière droite 10 / 11.
- Aucun servo ne renvoie sa position : `pidog start` alimente les pattes une par une droit vers la pose « couché » (pas 0), sans rien
  vérifier. À surveiller : le servo du haut **arrière gauche (canal 0)** a semblé bloqué puis immobile par moments le 29/12/2026, puis normal.
- Réveil **lent et doux** voulu par l'utilisateur (étirement naturel, jamais de sursaut) : garder ce rythme.

### Secrets et données personnelles
- Clés uniquement dans `extensions/pidog-agent/.env` (600), copie de secours `.secrets` ; le code lit `os.getenv()`.
  Jamais de clé dans un `.py`, un log, un commit ou un message.
- Ne jamais committer : `.env`, `.secrets`, `data/` (mémoire, galerie de visages), `visages_connus/`,
  `extensions/pidog-agent/models/`, `sounds/clips/*`, logs CLI.
- Outils sensibles de l'agent (`service_ctl`, `robot_faces enroll|forget`) : seulement sur demande explicite
  (`explicit=true`) ; le LLM ne doit pas pouvoir les déclencher seul.

## Commandes utiles (sur le Pi)

```bash
pidog start --wake --stream      # démarre daemon + réveil + agent vocal
pidog status | pidog sleep | pidog stop
pidog agent cli --debug          # agent texte, trace dans cli/debug_trace.log
tail -f ~/.local/state/pidog/daemon.log   # log du daemon, horodaté, gardé après un reboot (1 Mo + .old)
journalctl -u pidog-sound -f     # veille clap (journal système en mémoire : perdu au reboot)
systemctl status pidog-monitor.timer

# Bilan rapide de début de session
pidog status; systemctl --failed; systemctl is-active pidog-sound pidog-camera pidog-monitor.timer
vcgencmd measure_temp; vcgencmd get_throttled; free -h; wpctl status | head -30

# Tests (un seul fichier : -p ; `python3 -m unittest tests.test_x` ne marche pas, tests/ n'est pas un paquet)
cd ~/pidog/extensions/pidog-agent && python3 -m unittest discover -s tests -v
cd ~/pidog/extensions/pidog-agent && python3 -m unittest discover -s tests -p "test_media_audio.py"
~/pidog/extensions/pidog-monitor/tests/test_monitor.sh       # hors-ligne, PATH simulé, MON_DRY_RUN=1
```

Après modification de `pidog/*.py` : `pidog stop` puis `pidog start --wake` (le daemon garde l'ancien code en mémoire).
`pidog start --wake` dure ≈ 75 s : ne pas le croire bloqué.

**`pidog-sound` fait aussi la sieste et le sommeil profond**, pas seulement le clap : arrêté, le chien ne s'endort jamais seul.
Actif au boot (réactivé le 29/12/2026) ; il n'écoute les claps **que daemon arrêté** (`pidog stop` ou sommeil profond). En sieste,
seul « PiDog » réveille : sans micro / agent vocal, utiliser `pidog wake`, ou `pidog stop` puis double clap.

`pidog.service` n'est pas installé (lancement via `pidog start`) ; `pidog-agent-stream.service`
n'est pas installé : la voix est lancée par `bin/pidog` (`_start_stream`).

## Conventions

- Commits en français, style Conventional Commits : `feat(monitor): …`, `fix(sound): …`.
- Garder `pidog/` compatible avec l'API SunFounder d'origine ; les ajouts vont de préférence dans `extensions/`.
- Attention aux `grep` dans `.env`, `monitor.env` et les réglages d'addons Kodi : ils contiennent des clés, masquer les valeurs.
- Après une modification touchant au matériel, tester sur le Pi (en SSH) et vérifier l'absence de sous-tension.
