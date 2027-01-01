# PiDog

Robot chien [SunFounder PiDog](https://docs.sunfounder.com/projects/pidog/en/latest/) sur Raspberry Pi 4 + Robot HAT, étendu en
« chien vivant » : un daemon unique, un agent texte et voix, la veille au double clap et une surveillance automatique.

Fork de [sunfounder/pidog](https://github.com/sunfounder/pidog). Ce dépôt ne concerne **que le robot** ; Kodi et les jeux du même
Raspberry Pi ont leurs propres dépôts. Consignes de travail : [CLAUDE.md](CLAUDE.md).

## Contenu

| Dossier | Rôle | Origine |
|---|---|---|
| `bin/pidog` | commande unique : `start`, `wake`, `sleep`, `stop`, `status`, `agent` | nous |
| `pidog/` | bibliothèque du robot + daemon, réveil, son | SunFounder + nous |
| `extensions/pidog-agent/` | agent LLM, voix, vision, mémoire ([README](extensions/pidog-agent/README.md)) | nous |
| `extensions/pidog-sound/` | réveil au double clap, sieste, sommeil ([README](extensions/pidog-sound/README.md)) | nous |
| `extensions/pidog-monitor/` | contrôle de santé toutes les 15 min ([README](extensions/pidog-monitor/README.md)) | nous |
| `extensions/pidog-camera/` | caméra à distance, avec mot de passe, par Tailscale ([README](extensions/pidog-camera/README.md)) | nous |
| `extensions/pidog-servo-release/` | relâche les servos au démarrage du Pi | nous |
| `sounds/`, `examples/`, `basic_examples/`, `gpt_examples/`, `test/` | sons, exemples et tests | SunFounder surtout |

## Dépendances

- **Aucun autre projet n'est nécessaire.** Si Kodi ou RetroPie sont là, l'agent sait les piloter.
- `robot-hat` et `vilib` : bibliothèques SunFounder non modifiées, à cloner chez leur auteur. Jamais recopiées ici.
- Pas dans le dépôt : clés (`.env`), modèles de voix, mémoire et visages (`data/`), enregistrements sous droits (`sounds/clips/`).

## Installer sur un autre Raspberry Pi

1. Raspberry Pi OS 64 bits, I2C et SPI activés (`sudo raspi-config`), puis :
   ```bash
   sudo apt install -y git python3-pip python3-setuptools python3-smbus python3-spidev python3-lgpio \
       python3-gpiozero python3-opencv sox libportaudio2 portaudio19-dev
   ```
2. Bibliothèques, dans cet ordre (versions utilisées : robot-hat `4556bd8`, vilib `64c1e9a`) :
   ```bash
   cd ~ && git clone https://github.com/sunfounder/robot-hat.git && cd robot-hat && sudo python3 setup.py install
   cd ~ && git clone https://github.com/sunfounder/vilib.git && cd vilib && sudo python3 install.py
   cd ~ && git clone --depth 1 https://github.com/mdelsinne44/pidog.git && cd pidog && sudo python3 setup.py install
   cd ~/pidog && sudo bash i2samp.sh
   mkdir -p ~/.local/bin && ln -s ~/pidog/bin/pidog ~/.local/bin/pidog
   sudo ln -sfn ~/pidog/bin/pidog /usr/local/bin/pidog   # remplace la commande SunFounder créée par setup.py
   ```
   En cas de blocage, suivre la
   [documentation SunFounder](https://docs.sunfounder.com/projects/pidog/en/latest/python/python_start/install_all_modules.html).
3. Agent et voix :
   ```bash
   sudo pip install --break-system-packages vosk piper-tts python-dotenv requests sounddevice
   cd ~/pidog/extensions/pidog-agent && cp .env.example .env && chmod 600 .env   # puis y mettre les clés, ton prénom, ta ville
   ```
   Modèles à télécharger dans `extensions/pidog-agent/models/` : une voix [Piper](https://github.com/rhasspy/piper) française et
   `vosk-model-small-fr-0.22` ([Vosk](https://alphacephei.com/vosk/models)).
4. Services :
   ```bash
   sudo ~/pidog/extensions/pidog-sound/install.sh
   ~/pidog/extensions/pidog-monitor/install.sh
   sudo ~/pidog/extensions/pidog-camera/install.sh      # facultatif : caméra à distance
   cp ~/pidog/extensions/pidog-servo-release/pidog-servo-release.py ~/
   ~/pidog/bin/render_unit.sh ~/pidog/extensions/pidog-servo-release/pidog-servo-release.service \
       | sudo tee /etc/systemd/system/pidog-servo-release.service
   sudo systemctl enable pidog-servo-release
   ```
   Les fichiers `.service` contiennent `@USER@`, `@HOME@`, `@REPO@` : `bin/render_unit.sh` y met les vrais chemins.
5. Vérifier : `pidog start --wake`, puis `pidog status`.

À sauvegarder soi-même, car hors dépôt : `.env`, `data/`, `sounds/clips/`, `CLAUDE.local.md`, `~/.config/pidog-services/` (identifiants de la caméra) et `~/.config/pidog/`.

## Crédits

Bibliothèque, matériel et exemples : [SunFounder](https://www.sunfounder.com) (licence dans [LICENSE](LICENSE)).
La plupart des effets sonores viennent de [Zapsplat.com](https://www.zapsplat.com).
