# analyseCam

Prototype pour interroger l'API ACTIA Telecom APS et récupérer la liste des caméras exposées par l'hyperviseur.

## Informations issues du guide ACTIA

- L'API pour la liste des caméras se situe sur `https://<login>:<password>@<vms_hostname>:8043/api/v1/cameras_list`.
- L'authentification HTTP **Digest** est obligatoire (pas de Basic auth).
- L'adresse WAN communiquée dans le document `ACTIA TELECOM APS, Partenaires IA.pptx` est `90.63.186.243`.

## Prérequis

```bash
cd analyseCam
chmod +x setup_env.sh
./setup_env.sh
source .venv/bin/activate
```

## Structure du projet

```
analyseCam/
├── flask_app/
│   ├── app/
│   │   ├── __init__.py          # Application factory + extensions
│   │   ├── config.py            # Config Flask (dev/prod)
│   │   ├── settings.py          # Chargement .env + defaults ACTIA
│   │   ├── routes/
│   │   │   └── main.py          # UI : listing, flux MJPEG, détections
│   │   ├── services/
│   │   │   ├── actia.py         # Appels HTTP vers ACTIA
│   │   │   ├── streams.py       # Gestion RTSP/OpenCV + MJPEG
│   │   │   └── detections.py    # Inférence RT-DETR (GPU si dispo)
│   │   ├── templates/           # Jinja (dashboard)
│   │   └── static/              # CSS/JS communs
│   ├── models/
│   │   └── rtdetr-l.pt          # Poids RT-DETR par défaut
│   ├── run.py                   # Dev server `python flask_app/run.py`
│   ├── wsgi.py                  # Entrée prod (Gunicorn/Uvicorn…)
│   └── requirements.txt
├── docs/
│   └── video_stream.md          # Explications détaillées du flux vidéo
├── requirements.txt             # Même dépendances que flask_app/
└── .env (optionnel)
```

> La couche `services/` est prévue pour accueillir les prochains modules (tracking multi-classes, timers de stationnement, persistance en base, push API). Chaque fonctionnalité pourra exposer ses propres services/classes puis être branchée dans les blueprints ou des workers sans perturber les autres couches.

### Cheminement rapide vidéo

1. `app/settings.py` charge `.env` et expose les paramètres ACTIA.
2. `services/actia.py` récupère la liste des caméras (API REST).
3. `routes/main.py` affiche les caméras, gère la sélection multiple et expose `/stream/<id>` + `/detections/<id>`.
4. `services/streams.py` ouvre les flux RTSP via OpenCV, encode en JPEG et stocke la dernière frame.
5. `services/detections.py` exécute RT-DETR sur la dernière frame (GPU si disponible) et renvoie les classes les plus probables.
6. `/stream/<id>` diffuse un flux MJPEG consommé par l’interface, tandis que `/detections/<id>` renvoie les détections en temps réel.

Pour un schéma complet, voir `docs/video_stream.md`.

Vous pouvez créer un fichier `.env` à la racine du dossier (chargé automatiquement) :

```
DB_HOST=localhost         # mettre "db" si vous utilisez docker-compose
DB_PORT=3306
DB_NAME=analysecam
DB_USER=analysecam
DB_PASSWORD=analysecam
DISABLE_DB=0            # passez à 1 pour ignorer la base en local (tests rapides)

ACTIA_HOST=90.63.186.243
ACTIA_PORT=8043
ACTIA_LOGIN=arteka
ACTIA_PASSWORD=arteka11072025
ACTIA_VERIFY_TLS=false
ACTIA_RTSP_PORT=5554
ACTIA_RTSP_STREAM=0      # 0: flux principal, 1/2: secondaires
ACTIA_RTSP_MEDIA=video

# Tuning détection (latence)
RTDETR_DOWNSCALE=0.6     # 0.5-0.75 pour accélérer l'inférence (redimensionne la frame)
RTDETR_IMGSZ=640         # Taille d'entrée passée au modèle Ultralytics
RTDETR_MIN_INTERVAL=0.35 # Intervalle mini entre deux inférences; plus haut = moins de charge
RTDETR_TRACK_MAX_AGE=1.0 # Âge max (s) des détections réutilisées par le tracking
```

## Docker + MySQL

1. Copier le modèle d'environnement : `cp .env.example .env` puis compléter les variables ACTIA/DB si besoin.
2. Construire et lancer : `docker-compose up --build`.
3. L'API Flask est disponible sur `http://localhost:8000` et la base MySQL sur le port `3306`.
4. phpMyAdmin est exposé sur `http://localhost:8080` (variable `PMA_PORT`).
5. Hors Docker, configurez `DB_HOST=localhost` (ou l'IP/Unix socket de votre MySQL local) et assurez-vous que le serveur tourne.
6. Pour des tests rapides sans base, définissez `DISABLE_DB=1` dans `.env` : le projet démarre sans initialiser MySQL.

- Vérifier la connexion MySQL : `GET http://localhost:8000/db/health`
- Insérer une ligne de test : `POST http://localhost:8000/db/pings` avec `{"note": "ok"}` puis lister via `GET http://localhost:8000/db/pings`

### Réduire la latence des bounding boxes

- Baisser `RTDETR_DOWNSCALE` (ex: 0.5–0.75) pour redimensionner la frame avant inference.
- Ajuster `RTDETR_IMGSZ` (ex: 640) pour guider la taille d'entrée du modèle.
- Limiter la fréquence d'inférence : augmenter `RTDETR_MIN_INTERVAL` (ex: 0.4–0.6s) pour lisser la charge.
- Reposer davantage sur le cache pour le tracking : augmenter `RTDETR_TRACK_MAX_AGE` (ex: 1.2–1.5s) si la fluidité visuelle reste acceptable.

⚠️ Les variables numériques (ex: `RTDETR_MIN_INTERVAL`) ne doivent pas contenir de commentaires sur la même ligne, sinon elles retomberont sur les valeurs par défaut.

## Interface web

```bash
source .venv/bin/activate
python flask_app/run.py
```

Puis ouvrez http://localhost:5000 (ou port défini). La colonne de gauche permet de sélectionner plusieurs caméras ; chaque carte de la grille affiche le flux MJPEG et les détections RT-DETR associées et vous pouvez activer une surcouche « bounding boxes » en cochant l’option dédiée. L’URL RTSP utilisée est `rtsp://<login>:<password>@<host>:<ACTIA_RTSP_PORT>/<id>/push<ACTIA_RTSP_STREAM>/<ACTIA_RTSP_MEDIA>`. Ajustez les variables RTSP si nécessaire. `opencv-python` lit le flux côté backend, donc les identifiants ne sont pas exposés au navigateur.

⚠️ Le flux RTSP est converti en JPEG pour le navigateur : prévoyez une machine suffisamment puissante et une bonne connectivité réseau.

👉 Pour la conception détaillée (pipeline vidéo, extensions possibles tracking/stationnement), consultez `docs/video_stream.md`.
