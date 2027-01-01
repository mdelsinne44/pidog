# PiDog — caméra à distance

Regarder par les yeux du chien depuis un téléphone ou un ordinateur, chez soi ou en voyage, sans ouvrir de port sur la box.
Un petit serveur web tourne sur le Pi ; [Tailscale](https://tailscale.com) le rend joignable en HTTPS.

```
navigateur ──HTTPS──> Tailscale ──> 127.0.0.1:9000 (pidog-camera) ──> caméra
```

- **Caméra éteinte par défaut** : elle s'allume quand quelqu'un regarde, s'éteint au départ du dernier.
- **Mot de passe** sur toutes les pages ; 5 erreurs en 15 min = adresse bloquée 1 h.
- **Alerte sur le téléphone** (facultative) à chaque connexion hors de la maison et à chaque blocage.
- Aucun enregistrement, aucune détection de mouvement : c'est du direct.
- Le chien peut dormir : la caméra ne démarre ni le daemon, ni les servos.

> **Dépôt public.** Les noms et adresses de cette page sont des exemples. Ne jamais y mettre sa vraie adresse `*.ts.net`,
> son identifiant, son mot de passe, son sujet ntfy, ni une capture de la caméra.

## Installer

```bash
sudo apt install -y python3-picamera2 python3-flask python3-opencv
sudo ~/pidog/extensions/pidog-camera/install.sh
```

Le script installe `pidog-camera.service` (lancé au boot) et crée `~/.config/pidog-services/access` avec un mot de passe
aléatoire. Un fichier existant n'est jamais modifié. Voir ou changer le mot de passe (pris en compte tout de suite) :

```bash
nano ~/.config/pidog-services/access
```

Ce fichier peut servir à d'autres services du Pi : même identifiant, même mot de passe, mêmes réseaux de confiance.

Essai sur le réseau de la maison : `http://<adresse-du-pi>:9000`. Cette adresse est en HTTP, donc le mot de passe y circule
en clair : à réserver à un réseau de confiance.

## Accès à distance avec Tailscale

Installer Tailscale sur le Pi ([guide](https://tailscale.com/download/linux)), puis `sudo tailscale up`. Choisir ensuite :

| | `serve` (conseillé) | `funnel` |
|---|---|---|
| Qui peut atteindre la page | seulement tes appareils Tailscale | tout Internet, le mot de passe reste demandé |
| Sur le téléphone | application Tailscale nécessaire | un simple navigateur |

```bash
sudo tailscale serve --bg 9000      # privé
sudo tailscale funnel --bg 9000     # public
sudo tailscale funnel --bg --set-path=/camera 9000   # ou sous un chemin, pour laisser la racine à un autre service
tailscale funnel status             # affiche l'adresse, du type https://mon-pi.exemple.ts.net
```

Le réglage est conservé après un redémarrage. Au premier usage, Tailscale peut demander d'activer HTTPS ou Funnel dans sa
console. Tout couper (efface **toute** la configuration serve et funnel du Pi) :

```bash
sudo tailscale funnel reset
```

### Rester anonyme

- **Le nom de la machine devient public** dès que HTTPS est activé : les certificats sont inscrits dans des registres
  consultables par tous (*Certificate Transparency*). Avant d'activer HTTPS, choisir dans la console Tailscale un nom neutre,
  sans prénom, ville ni marque.
- L'adresse n'est donc pas un secret : avec `funnel`, seul le mot de passe protège l'image. Le prendre long et unique.
- La page de refus ne dit pas de quel projet il s'agit.
- Prévenir les personnes qui peuvent être filmées.

## Alertes sur le téléphone (ntfy)

1. Fabriquer un sujet impossible à deviner : `python3 -c 'import secrets; print(secrets.token_urlsafe(24))'`.
2. S'y abonner dans l'application [ntfy](https://ntfy.sh).
3. Ajouter `NTFY_TOPIC=<le sujet>` dans `~/.config/pidog/camera.env`, puis redémarrer le service.

Le sujet est un secret : qui le connaît lit les alertes. Elles contiennent l'adresse IP du visiteur, jamais d'image, et passent
par le serveur ntfy.sh (`NTFY_SERVER` pour en utiliser un autre).

## Réglages

Accès, dans `~/.config/pidog-services/access`, sans redémarrage : `STREAM_USER`, `STREAM_PASSWORD` (vide = tout est refusé) et
`TRUSTED_NETS`, réseaux qui entrent **sans mot de passe** (ex. `192.168.0.0/16,100.64.0.0/10` : maison, invités compris, et Tailscale).

Le reste, facultatif, dans `~/.config/pidog/camera.env`, puis `sudo systemctl restart pidog-camera` :

| Variable | Défaut | Rôle |
|---|---:|---|
| `HOST` / `PORT` | `0.0.0.0` / `9000` | écoute ; `HOST=127.0.0.1` = accès par Tailscale seulement |
| `WIDTH`, `HEIGHT`, `FPS` | `640`, `480`, `30` | image |
| `JPEG_QUALITY` | `80` | baisser si la connexion est lente |
| `VFLIP` / `HFLIP` | `false` | retourner l'image |
| `AUTH_MAX_FAILS`, `AUTH_WINDOW`, `AUTH_BLOCK` | `5`, `900`, `3600` | erreurs permises, période et blocage (s) |
| `NTFY_TOPIC`, `NTFY_SERVER`, `NTFY_EVERY` | vide, `https://ntfy.sh`, `3600` | alertes ; délai entre deux pour la même adresse (s) |

Routes : `/` (page, plein écran avec `F`), `/mjpg` (flux), `/mjpg.jpg` et `/mjpg.png` (photo), `/api/status` (JSON).
L'agent du chien utilise `/mjpg.jpg` quand la caméra est déjà prise par le flux : garder le port 9000, ou régler
`PIDOG_CAMERA_SNAPSHOT_URL` dans son `.env`.

## Dépannage

```bash
systemctl status pidog-camera
journalctl -u pidog-camera -f                  # allumages et erreurs
journalctl -u pidog-camera | grep auth:        # mots de passe refusés, adresses bloquées
cd ~/pidog/extensions/pidog-camera && python3 -m unittest discover -s tests   # sans caméra
```

- **429 « Too many attempts »** : adresse bloquée. Attendre 1 h, ou redémarrer le service.
- **503 « Camera unavailable »** : caméra prise par un autre programme ou nappe débranchée.
- Ne pas copier ces journaux dans une issue publique : ils contiennent des adresses IP.

## Désinstaller

```bash
sudo tailscale funnel reset
sudo systemctl disable --now pidog-camera
sudo rm /etc/systemd/system/pidog-camera.service && sudo systemctl daemon-reload
```
