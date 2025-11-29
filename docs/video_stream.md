# Processus de récupération vidéo

Cette documentation détaille le chemin complet permettant d’afficher un aperçu vidéo dans `analyseCam`.

## Vue d'ensemble du pipeline

1. **Chargement de la configuration** – `flask_app/app/settings.py` lit `.env` et transmet les identifiants/URL aux autres modules.
2. **Découverte HTTP** – `flask_app/app/services/actia.py` récupère la liste des caméras auprès de l'hyperviseur ACTIA (API REST).
3. **Interface Flask** – `flask_app/app/routes/main.py` rend la liste (sélection multiple), propose l’option « bounding boxes » et appelle `/stream/<id>` + `/detections/<id>`.
4. **Capture RTSP** – `flask_app/app/services/streams.py` gère une connexion `cv2.VideoCapture` par caméra, encode en JPEG et mémorise la dernière frame.
5. **Détection temps réel** – `flask_app/app/services/detections.py` exécute RT-DETR (GPU si dispo) sur la dernière frame.
6. **Diffusion MJPEG** – l’endpoint `/stream/<id>` pousse les JPEG via un flux `multipart/x-mixed-replace`, consommé par la balise `<img>` du navigateur.

## 1. Découverte des caméras

1. L’application Flask (`flask_app/app/routes/main.py`) charge automatiquement les variables définies dans `.env`.
2. Au chargement de la page, `fetch_camera_list` (`flask_app/app/services/actia.py`) appelle `https://<host>:8043/api/v1/cameras_list` avec authentification HTTP Digest.
3. Le JSON retourné est rendu dans la colonne de gauche ; un clic sur une caméra génère un appel `GET /stream/<camera_id>`.

## 2. Construction de l’URL RTSP

1. Pour chaque caméra, on reconstruit l’URL RTSP à partir des paramètres ACTIA :
   ```
   rtsp://<login>:<password>@<host>:<ACTIA_RTSP_PORT>/<id>/push<ACTIA_RTSP_STREAM>/<ACTIA_RTSP_MEDIA>
   ```
2. Par défaut : `ACTIA_RTSP_PORT=5554`, `ACTIA_RTSP_STREAM=0` (flux principal), `ACTIA_RTSP_MEDIA=video`.

## 3. Lecture du flux côté serveur

1. `flask_app/app/services/streams.py` contient un `RTSPStreamManager` qui maintient un worker OpenCV par caméra/flux.
2. Chaque `RTSPStreamWorker` ouvre `cv2.VideoCapture(url)` et lit en boucle `capture.read()` ; une fois l’image obtenue, elle est encodée en JPEG (`cv2.imencode(".jpg")`).
3. La dernière frame encodée et son horodatage sont conservés dans la mémoire du worker.
4. Si `read()` échoue (caméra déconnectée, réseau lent…), le worker relâche la capture, attend ~3 s puis retente la connexion. Une frame reste « fraîche » pendant 10 s ; au-delà, on renvoie un placeholder.

## 4. Conversion MJPEG pour le navigateur

1. La route `/stream/<camera_id>` appelle `generate_frames`, qui récupère le worker correspondant.
2. Tant qu’une frame fraîche est disponible, elle est envoyée sous la forme `multipart/x-mixed-replace` (MJPEG). Cette technique permet au navigateur d’afficher un `<img src="/stream/...">` qui se met à jour en continu.
3. Si aucune frame n’est disponible (caméra lente ou hors ligne), une image de placeholder est envoyée toutes les ~500 ms pour éviter que l’aperçu reste figé sur un écran noir. Dès qu’une frame arrive, elle remplace automatiquement le placeholder.

## 5. Détection RT-DETR

1. La route `/detections/<camera_id>` récupère la dernière frame brute via `streams.manager`.
2. `services/detections.py` applique RT-DETR et renvoie les `N` meilleures classes + pourcentages.
3. Le frontend interroge `/detections/<camera_id>` toutes les ~800 ms pour afficher les détections sous chaque flux.
4. Ce composant est prévu pour accueillir ensuite le tracking multi-objets ou les timers de stationnement (ex. nouvelle couche `services/tracking.py` qui consommerait les boîtes RT-DETR).

## 6. Impact et limites

- Tout le décodage/encodage se fait côté serveur, ce qui évite d’exposer les identifiants RTSP au navigateur.
- Le throughput dépend des ressources de la machine hébergeant Flask : ajouter plusieurs caméras augmentera la charge CPU.
- En cas de flux très instable, il peut être nécessaire de :
  - passer sur le flux secondaire (`ACTIA_RTSP_STREAM=1`);
  - ajouter la prise en charge de GStreamer/FFmpeg pour plus de robustesse ;
  - ajuster `reconnect_delay` ou `stale_after` dans `RTSPStreamWorker`.
