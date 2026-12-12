# Répliques audio de PiDog

Déposez ici de courts fichiers audio (`.wav`, `.mp3`, `.ogg`, `.flac`,
`.m4a`, `.opus`). Le **nom du fichier** donne les mots qu'il remplace, au
début d'une réponse à « PiDog » ou d'un salut après un clap :

| Fichier | Phrase | Résultat |
|---|---|---|
| `zog-zog.mp3` | « Zog zog ? » | la réplique seule |
| `zog-zog.mp3` | « Zog zog. Je t'écoute, Camille. » | la réplique, puis Piper : « Je t'écoute, Camille. » |
| `wololo.mp3` | « Wololo. Te voilà converti, Camille. » | la réplique, puis Piper : « Te voilà converti, Camille. » |
| `encore-du-travail.wav` | « Encore du travail, Camille ? » | la réplique, puis Piper : « Camille ? » |

Casse, accents et ponctuation ne comptent pas (`Zog zog.mp3` = `zog-zog.mp3`).
Seul le premier morceau de phrase (jusqu'à la première virgule ou ponctuation
finale) peut être remplacé. Sans fichier, Piper dit toute la phrase.

Au démarrage de l'agent vocal, les fichiers sont convertis (mono 22,05 kHz) et
leur volume est harmonisé avec la voix Piper (`ffmpeg loudnorm`). Un fichier
ajouté est pris en compte au prochain réveil. Dossier : `PIDOG_CLIPS_DIR`.

Les phrases se règlent avec `PIDOG_WAKE_ACK_PHRASES` et
`PIDOG_FACE_GREET_PHRASES` (voir `extensions/pidog-sound/README.md`).

**Droits** : les voix de jeux (Warcraft, Age of Empires…) appartiennent à leurs éditeurs.
Utilisez des fichiers tirés de votre propre copie du jeu, pour un usage
privé. Ce dossier est exclu de git : rien n'y est publié.
