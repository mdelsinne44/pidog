# PiDog — veille sonore (double clap)

Ce service maintient le PiDog en veille avec **uniquement** le capteur de
direction sonore actif. Les servomoteurs, le gyroscope et les LED ne sont pas
initialisés : `Pidog()` n'est jamais instancié dans le processus de veille.

Au démarrage du Raspberry Pi :

- `pidog-camera.service` sert le flux vidéo web (port 9000) ;
- `pidog-sound.service` écoute les claps (SPI0 + GPIO6, consommation minimale) ;
- le chien reste couché, servos relâchés.

Quand **deux claps** sont détectés à moins de 1,2 s d'intervalle :

1. le service ferme explicitement SPI et GPIO6 (sinon `Pidog()` ne peut pas
   ouvrir ses oreilles) ;
2. il lance `pidog start --wake` ;
3. le daemon démarre le robot puis exécute la séquence de réveil :
   - LED jaune chaude en respiration lente,
   - passage en position assise **lent**, sans grand stretch (c'est ce
     stretch qui faisait pencher le chien et bouger une seule patte),
   - une fois assis seulement : annonce vocale façon « commandant de bord »
     (date et heure, météo de ta ville avec vent, éphéméride du jour, petite
     blague satirique),
   - pendant l'annonce : légers mouvements de tête (gauche, droite,
     hochement) à vitesse basse, avec retour au centre entre chaque geste,
   - LED verte en respiration = **prêt**,
   - petit battement de queue.

La micro-stabilisation automatique de la tête est coupée pendant le réveil :
son aller-retour `[5,5,5] -> [0,0,0]` ajoutait un micro-mouvement à chaque
mouvement de jambes, perçu comme un tremblement.

Le service reste ensuite en veille : il attend l'arrêt du daemon
(`pidog stop`, ou le sommeil profond automatique) pour réarmer le capteur.

## Cycle de la journée

| État | Posture | Tête | LED | Agent vocal | Réveil |
|---|---|---|---|---|---|
| **Éveillé** | garde sa posture | droite, suit les claps | humeur | actif | — |
| **Sieste** (10 min sans interaction) | couché | un peu baissée, relâchée | bleu très doux, respiration lente | actif | « PiDog » |
| **Sommeil profond** (6 h) | couché | baissée, tout relâché | éteintes | arrêté | double clap |

### Réveil par double clap

1. pidog-sound valide le double clap et retient sa **direction** ;
2. il libère le capteur (SPI + GPIO6 **et** la pin factory gpiozero, sinon le
   daemon n'a pas d'oreilles : « GPIO busy ») ;
3. `pidog start --wake --stream --look <direction>` lance **tout de suite** le
   chargement de la voix Piper (≈ 10 s sur un Pi 4, 1 cœur à 100 %), puis
   démarre le daemon avec l'**init officielle SunFounder** : servos alimentés
   **un par un** (0,15 s d'écart, pattes dans l'ordre 0,2,4,6,1,3,5,7) jusqu'à
   la pose couchée, tête baissée. Alimenter tous les servos d'un coup provoque
   une sous-tension : le Pi a figé puis redémarré en plein étirement
   (`journalctl -k` : « Undervoltage detected »). Les oreilles sont coupées
   pendant tout le réveil (ses bips, ses moteurs et sa voix ne doivent pas lui
   faire tourner la tête) ;
4. **LED jaune** en respiration ; le texte de l'annonce se prépare en fond ;
5. **action `wake_up`, jouée par le daemon** :
   - pause de 0,6 s (alimentation stabilisée), petits gestes de tête
     « endormis » ;
   - tant que la voix se charge (fichier témoin `/tmp/pidog-voice-loading`,
     au plus `PIDOG_WAKE_VOICE_WAIT` s) : il émerge doucement, **tête
     seulement**. Le chargement Piper (CPU) et l'étirement (8 servos) en même
     temps provoquaient une sous-tension ; chacun seul, non ;
   - puis, en même temps : phrase R2D2 façon Star Wars (~4 s de bips
     enchaînés au hasard, `PIDOG_R2D2_SECONDS`) et étirement **échelonné**
     (pattes avant d'abord, arrière ensuite), puis passage assis ;
   - se termine **assis, tête tournée vers les claps**, regard horizontal
     (pitch -30 assis : jamais le plafond) ;
6. **annonce** sans attendre, la voix étant déjà chargée (date, heure, météo,
   éphéméride, pensée du jour), avec de petits
   gestes de tête autour de la personne, toujours à hauteur « assis » ;
7. **tête droite** (dans l'axe, regard horizontal) ;
8. **LED verte**, petit battement de queue ; les oreilles se rallument ;
9. l'agent vocal démarre et annonce qu'il est prêt.

La chorégraphie est dans le daemon car les appels RPC sont sérialisés : un
geste de tête envoyé par `wake.py` attendrait la fin de l'étirement.

### Éveillé

- Le chien ne change **jamais** de posture de lui-même : seul un ordre
  explicite (« assis », « debout », « couché »…) le fait.
- **Oreilles** : un clap (ou un son net) lui fait tourner la tête vers la
  source (au plus une fois toutes les 2,5 s ; pas pendant qu'il parle, ni
  pendant un mouvement ou dans la seconde qui suit, ni 3 s après ses propres
  aboiements / bips ; ignoré pendant la sieste), avec une petite phrase
  R2D2 de 2,5 s (`PIDOG_EARS_R2D2_SECONDS`, `0` = muet ; ses propres bips
  sont ignorés par les oreilles). S'il **reconnaît la personne** (caméra +
  reconnaissance faciale locale, `faces.py`), il la salue par son prénom avec
  son caractère (« Oui, Camille ? », « Applaudir pour appeler son chien,
  Camille. Audacieux. Je t'écoute. »…) puis écoute directement, comme après
  « PiDog » (pas plus d'une fois toutes les 20 s, jamais pendant une
  conversation). **Après 20 s, il recentre la
  tête** (`PIDOG_EARS_RETURN_SEC`), sauf si elle a bougé entre-temps. Ces réactions ne comptent
  pas comme interaction : un bruit de fond ne l'empêche pas de dormir.
- **Tête « droite » selon la posture** : assis, le corps est incliné, donc
  le daemon compense de -30 (`PIDOG_SIT_HEAD_PITCH`) toute commande de tête
  (émotions, LLM, oreilles). Sinon « tête droite » = regard au plafond.
- **`stable()` coupé par défaut** (`PIDOG_AUTO_STABLE=0`) : cette ancienne
  micro-stabilisation remettait la tête à pitch 0 après chaque mouvement de
  pattes (plafond quand il est assis) et la *tenait*.
- **Anti-tremblement** : dès que la tête et la queue sont immobiles depuis
  1,5 s (`PIDOG_HEAD_RELAX_SEC`), leur PWM est coupé. Un servo qui « tient » la
  tête oscille sous son poids : c'était le tremblement. Le geste suivant
  réalimente le servo tout seul.

### Sieste (10 min)

Couché lentement, tête un peu baissée, queue au repos ; le daemon attend la
**fin réelle** des mouvements, puis coupe le PWM des 12 servos. LED bleue très
douce en respiration lente = « réveillable avec PiDog ».

« PiDog » pendant la sieste : LED d'écoute (magenta, rapide), il **relève la
tête** (tournée vers la voix si le capteur de direction l'a captée) (éveillé = tête droite) en restant couché, répond « Oui ? » ou « Je
t'écoute. », puis écoute. Avant tout mouvement de pattes après une sieste,
les servos des pattes sont réalimentés **un par un** (même anti-pic de
courant qu'à l'init).

### Sommeil profond (6 h)

`pidog stop` : agent arrêté, couché, tête baissée, LED éteintes, threads
arrêtés **avant** de couper le PWM des 12 servos, GPIO/I2C rendus. Seul le
double clap le réveille.

Une **interaction** = mouvement, action, LED, son ou parole de l'agent (y
compris `DogClient.touch()`). Les `ping`/`status`, lectures de capteurs et
réactions des oreilles ne comptent pas.

## Installation

```bash
sudo ~/pidog/extensions/pidog-sound/install.sh
```

Vérification :

```bash
systemctl status pidog-sound.service
journalctl -u pidog-sound.service -f
```

Pour désinstaller :

```bash
sudo systemctl disable --now pidog-sound.service
sudo rm /etc/systemd/system/pidog-sound.service
sudo systemctl daemon-reload
```

## Utilisation manuelle

```bash
# Démarre le daemon et réveille le chien (même séquence que le double clap)
pidog start --wake

# Réveille un chien dont le daemon est déjà prêt
pidog wake

# État du daemon / robot
pidog status
```

`pidog start` sans `--wake` conserve l'ancien comportement : le daemon démarre
et le chien reste couché. C'est utile pour l'agent vocal ou les scripts qui
veulent gérer eux-mêmes les mouvements.

## Réglages

Les variables peuvent être modifiées dans l'unité systemd
(`/etc/systemd/system/pidog-sound.service`) puis :

```bash
sudo systemctl daemon-reload
sudo systemctl restart pidog-sound.service
```

| Variable | Défaut | Rôle |
|---|---:|---|
| `PIDOG_CLAP_MAX_GAP` | `1.2` | écart maximum entre les deux claps (s) |
| `PIDOG_CLAP_DEBOUNCE` | `0.35` | anti-rebond / écho d'un même clap (s) |
| `PIDOG_CLAP_REQUIRED` | `2` | nombre de claps requis (minimum 2) |
| `PIDOG_SOUND_GRACE` | `6.0` | ignore les bruits des premières secondes |
| `PIDOG_SOUND_POLL` | `0.03` | période d'écoute (s) |
| `PIDOG_IGNORE_MEDIA` | `1` | ignorer claps et sons tant que le Pi joue du son (Kodi, jeu…) ; vaut aussi pour le daemon |
| `PIDOG_SOUND_VOLUME` | `80` | volume (%) des sons et de la voix du chien (daemon, agent) |
| `PIDOG_SOUND_RETRY` | `10` | attente avant nouvel essai capteur (s) |
| `PIDOG_SOUND_IDLE_POLL` | `3` | période de surveillance du daemon (s) |
| `PIDOG_START_TIMEOUT` | `180` | budget max pour `pidog start --wake` (s) |
| `PIDOG_SOUND_REARM` | `1` | `0` = quitter après le premier démarrage |
| `PIDOG_SOUND_IDLE_TIMEOUT` | `600` | inactivité avant la sieste (s), `0` = jamais |
| `PIDOG_SOUND_DEEP_TIMEOUT` | `21600` | inactivité avant le sommeil profond (s), `0` = jamais |
| `PIDOG_SOUND_STREAM` | `1` | lancer l'agent vocal au réveil par double clap |
| `PIDOG_STOP_TIMEOUT` | `90` | budget max pour `pidog stop` (s) |
| `PIDOG_WAKE_STRETCH` | `always` | étirement au réveil : `always`, `daily`, `never` |
| `PIDOG_WAKE_LEGS_SPEED` | `25` | vitesse des pattes pendant l'étirement ; plus haut = risque de sous-tension |
| `PIDOG_WAKE_VOICE_WAIT` | `8` | attente max de la fin du chargement de la voix avant l'étirement (s) |
| `PIDOG_R2D2_SECONDS` / `PIDOG_R2D2_VOLUME` | `4` / `100` | durée et volume de la phrase R2D2 du réveil (relatif à `PIDOG_SOUND_VOLUME`) |
| `PIDOG_SOFT_INIT` | `0` | `1` = n'alimenter aucun servo à l'init (déconseillé : premier mouvement de tous les servos d'un coup) |
| `PIDOG_HEAD_RELAX_SEC` | `1.5` | tête immobile depuis N s → PWM coupé (daemon), `0` = jamais |
| `PIDOG_SLEEP_HEAD_PITCH` | `-20` | inclinaison de la tête en sieste / sommeil (daemon) |
| `PIDOG_NAP_LED_COLOR` / `_BPS` / `_BRIGHTNESS` | `blue` / `0.15` / `0.08` | LED de sieste (daemon) |
| `PIDOG_LISTEN_LED_COLOR` / `_BPS` | `magenta` / `2.0` | LED d'écoute après « PiDog » (daemon) |
| `PIDOG_EARS_TRACK` | `1` | tourner la tête vers les sons quand il est éveillé (daemon) |
| `PIDOG_EARS_R2D2_SECONDS` | `2.5` | bips R2D2 quand il se tourne vers un son, `0` = muet (daemon) |
| `PIDOG_FACE_GREET` | `1` | saluer par son prénom une personne reconnue après un clap (agent) |
| `PIDOG_FACE_GREET_COOLDOWN` | `20` | délai minimal entre deux saluts (s) |
| `PIDOG_FACE_GREET_PHRASES` | (15 phrases, dont des clins d'œil Warcraft) | phrases séparées par `\|`, `{name}` = prénom (agent) |
| `PIDOG_LISTEN_SOUND_WINDOW` | `3` | « PiDog » : regarde d'où venait le dernier son capté dans ces N s (daemon) |
| `PIDOG_CLIPS_DIR` | `sounds/clips` | répliques audio (vraie voix, ex. péon orc) qui remplacent le début d'une réponse ; voir `sounds/clips/README.md` (agent) |
| `PIDOG_EARS_COOLDOWN` | `2.5` | délai minimal entre deux réactions aux sons (s) |
| `PIDOG_WAKE_ACK` | `1` | répondre « Oui ? » / « Je t'écoute. » au wake word (agent) |
| `PIDOG_WAKE_ACK_PHRASES` | `Oui ?\|Je t'écoute.` + 5 clins d'œil Warcraft (« Encore du travail ? », « Zog zog ? »…) | réponses possibles, séparées par `\|` (agent) |

## Points d'attention

- **Un seul propriétaire du capteur.** Le service de veille libère SPI/GPIO6
  avant de lancer `Pidog()`. Si le daemon est déjà prêt au démarrage du
  service, la veille se met en pause sans ouvrir le capteur.
- **Pas de `Pidog()` dans la veille.** Le script importe seulement
  `pidog.sound_direction.SoundDirection` (spidev + gpiozero).
- **Tête qui tremble.** Le réveil coupe la micro-stabilisation automatique
  (`set_auto_stable(False)`) et n'utilise que des gestes lents en lacet ou en
  tangage pur, avec retour au centre entre chaque geste. Si le tremblement
  revient pendant une autre action, réduisez `HEAD_TURN_SPEED` ou espacez les
  mouvements de tête.
- **Batterie.** La séquence de réveil passe par la couche d'actions sûre du
  daemon : si la tension est trop basse, le mouvement est refusé et la LED
  passe au rouge. Rechargez le PiDog avant de réessayer.
- **Réarmement.** Après un `pidog stop`, le service attend la fin réelle du
  processus du daemon (il ferme son socket avant de rendre le GPIO), puis
  réarme le capteur tout seul. S'il est en pause à cause d'un daemon en erreur, arrêtez le daemon
  avec `pidog stop` pour libérer le matériel.
- **Caméra.** `pidog-camera.service` reste indépendant : la caméra n'est
  alimentée que lorsqu'un client regarde le flux.
