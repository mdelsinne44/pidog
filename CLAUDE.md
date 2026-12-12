# CLAUDE.md — PiDog

Fork personnel de la bibliothèque SunFounder `pidog` (robot chien sur Raspberry Pi 4 + Robot HAT),
étendu en « chien vivant » : daemon unique, agent vocal/CLI à LLM, veille au double clap, monitor.
Langue du projet : **français** (code commenté, docs, messages de commit).

## Accès et environnement

- Le dépôt est édité depuis Windows via le partage SMB `\\raspberrypi\utilisateur\pidog`
  (= `/home/utilisateur/pidog` sur le Pi).
- **Exécuter / tester sur le Pi en SSH** : `ssh utilisateur@raspberrypi` (authentification par clé ;
  en non-interactif : `ssh -o BatchMode=yes utilisateur@raspberrypi '<commande>'`).
- Windows ne peut pas importer `pidog/service.py` (`fcntl`) ni le matériel : tout test réel se fait sur le Pi
  avec `python3`.
- `sudo` demande un mot de passe : le demander à l'utilisateur, ne jamais l'écrire nulle part.
- **Écrire via le partage SMB fait perdre le bit exécutable** (ex. `bin/pidog` → « Permission denied »).
  Après modification d'un script, restaurer sur le Pi : `git ls-files -s` montre les `100755`, puis `chmod +x`.
- Git depuis Windows : ajouter `-c safe.directory='*'` (propriétaire du partage différent).
- Remotes : `origin` (fork) et `upstream` (sunfounder/pidog). Branche de travail : `master`.

## Architecture

```
bin/pidog                         CLI unique : start [--wake --stream --look DEG] | wake | sleep | stop | status | agent cli|stream
pidog/                            lib SunFounder (pidog.py, walk/trot, sh3001, rgb_strip…) + ajouts :
  service.py                      DogService : lock /tmp/pidog.lock, socket JSON /tmp/pidog.sock, proxy RPC
  wake.py, greeting.py            séquence de réveil et annonce vocale (heure, météo, éphéméride)
  robot_actions.py                ACTION_CATALOG / RobotActions
extensions/pidog-agent/           agent LLM : cli/agent_cli.py (texte, function calling), stream/agent_stream.py (voix)
  tools.py, llm_providers.py      outils partagés + fournisseurs (Groq, OpenRouter, Gemini, local) avec replis
  memory.py                       mémoire SQLite + FTS5 (data/memory.db)
  vision.py, faces.py             caméra + description cloud ; reconnaissance faciale 100 % locale (data/faces.db)
  voice.py, stt.py                Piper TTS, Vosk/Whisper STT
  pidog_service_daemon.py         point d'entrée du daemon (lancé par `pidog start` ou pidog.service)
extensions/pidog-sound/           service de veille : écoute le double clap (SPI0 + GPIO6) → `pidog start --wake --stream`
extensions/pidog-monitor/         health-check systemd (oneshot + timer 15 min), réparations en whitelist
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

### Alimentation (le Pi est alimenté par la batterie du Robot HAT)
- Alimenter tous les servos d'un coup = sous-tension → Pi figé puis reboot. Garder l'**init officielle
  un-par-un** et réactiver les pattes une à une après une sieste.
- Ne jamais lancer un travail CPU lourd (chargement Piper ≈ 10 s, etc.) pendant un grand mouvement de pattes.
- Vérifier : `journalctl -k -b | grep -i undervoltage`.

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
tail -f /tmp/pidog-daemon.log    # log du daemon lancé à la main
journalctl -u pidog-sound -f     # veille clap
systemctl status pidog-monitor.timer

# Tests
cd ~/pidog/extensions/pidog-agent && python3 -m unittest discover -s tests -v
~/pidog/extensions/pidog-monitor/tests/test_monitor.sh       # hors-ligne, PATH simulé, MON_DRY_RUN=1
```

`pidog.service` n'est pas activé au boot (lancement via `pidog start`) ; `pidog-agent-stream.service`
n'est pas installé : la voix est lancée par `bin/pidog` (`_start_stream`).

## Conventions

- Commits en français, style Conventional Commits : `feat(monitor): …`, `fix(sound): …`.
- Garder `pidog/` compatible avec l'API SunFounder d'origine ; les ajouts vont de préférence dans `extensions/`.
- Après une modification touchant au matériel, tester sur le Pi (en SSH) et vérifier l'absence de sous-tension.
