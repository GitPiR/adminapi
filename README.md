# adminapi : micro-API d'administration de conteneurs

API REST (Python, FastAPI) qui pilote les conteneurs Docker de la machine et tient leur
inventaire à jour dans NetBox.

- Elle ne voit et ne touche que les conteneurs portant le label `adminapi.managed=true`.
  Tout autre conteneur est, pour elle, inexistant (404).
- Chaque conteneur géré a sa machine virtuelle dans le cluster NetBox `docker-local`,
  dont le statut suit l'état du conteneur.
- Un webhook redémarre automatiquement un conteneur tombé en panne.
- `/metrics` expose l'état du parc au format Prometheus.

## Configuration

Toute la configuration vient de variables d'environnement. Copier `.env.example` en `.env`
puis le remplir. Le fichier `.env` n'est jamais versionné.

| Variable | Contenu |
|---|---|
| `DOCKER_API_URL` | adresse de l'API Docker Engine |
| `NETBOX_URL` | adresse de NetBox |
| `NETBOX_TOKEN` | token NetBox (`nbt_<clé>.<token>`) |
| `API_TOKEN_ADMIN` | token du rôle admin |
| `API_TOKEN_READER` | token du rôle lecteur |
| `WEBHOOK_SECRET` | secret partagé avec l'émetteur d'alertes |

Les secrets se génèrent, ils ne s'inventent pas :

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

L'API refuse de démarrer si l'une de ces variables est absente ou vide.

## Lancer

Tout l'environnement (API Docker, NetBox, et l'API elle-même) :

```bash
cp .env.example .env      # puis remplir les valeurs
docker compose up -d --build
```

L'API écoute sur <http://127.0.0.1:8000>, sa documentation interactive est sur
<http://127.0.0.1:8000/docs>. NetBox met quelques minutes à démarrer la première fois.

L'image seule :

```bash
docker build -t adminapi .
docker run -p 8000:8000 --env-file .env adminapi
```

## Routes

| Route | Accès | Réponses |
|---|---|---|
| `GET /health` | ouvert | 200 `{"status": "ok"}` |
| `GET /metrics` | ouvert | 200, texte Prometheus |
| `GET /containers` | lecteur, admin | 200 liste ; 401 |
| `GET /containers/{id}` | lecteur, admin | 200 ; 401, 404 |
| `POST /containers` | admin | 201 ; 401, 403, 409 (nom pris), 422 |
| `POST /containers/{id}/stop` | admin | 200 ; 401, 403, 404, 409 (déjà arrêté) |
| `POST /containers/{id}/start` | admin | 200 ; 401, 403, 404, 409 (déjà démarré) |
| `DELETE /containers/{id}` | admin | 204 ; 401, 403, 404 |
| `POST /webhooks/alerts` | secret `X-Webhook-Secret` | 202 ; 401, 404, 422 |

Si Docker ou NetBox ne répond pas, l'API renvoie 502.

Authentification : header `Authorization: Bearer <token>`. Sans token valide : 401 ; token
lecteur sur une écriture : 403.

Corps de `POST /containers` : `{"name": "web1", "image": "nginx:alpine"}`, avec un nom au
format `^[a-z][a-z0-9-]{1,30}$` et une image parmi `nginx:alpine`, `redis:alpine`,
`httpd:alpine`.

Exemple :

```bash
curl -s -H "Authorization: Bearer $API_TOKEN_ADMIN" -H "Content-Type: application/json" \
     -d '{"name": "web1", "image": "nginx:alpine"}' http://127.0.0.1:8000/containers
```

## Webhook d'auto-remédiation

`POST /webhooks/alerts` avec le header `X-Webhook-Secret` et le corps
`{"alert": "container_down", "container": "web1"}` : le conteneur est redémarré et sa machine
virtuelle repasse en `active`. S'il tourne déjà, rien n'est fait.

`surveillant.py` joue le rôle de l'outil de supervision : il envoie une alerte pour chaque
conteneur géré arrêté.

```bash
python surveillant.py
docker stop web1          # le surveillant le fait redémarrer dans les 5 secondes
```

## Métriques

```
# TYPE adminapi_containers gauge
adminapi_containers{state="exited"} 1
adminapi_containers{state="running"} 2
# TYPE adminapi_remediations_total counter
adminapi_remediations_total 3
```

- `adminapi_containers` : nombre de conteneurs gérés par état, lu dans Docker à chaque appel ;
- `adminapi_remediations_total` : redémarrages déclenchés par le webhook depuis le lancement.

## Tester

```bash
pip install requests
python verifier.py                  # tous les blocs
python verifier.py lecture webhook  # certains blocs
```

Le vérificateur appelle l'API, puis constate directement dans Docker et NetBox que ce qu'elle
annonce est vrai. Il ne manipule que des conteneurs nommés `verif-…`.

## Fichiers

| Fichier | Rôle |
|---|---|
| `main.py` | l'API |
| `Dockerfile`, `requirements.txt` | l'image de l'API |
| `docker-compose.yml` | l'environnement complet |
| `contrat-openapi.yaml` | le contrat de l'API |
| `verifier.py` | le vérificateur |
| `surveillant.py` | l'émetteur d'alertes |
| `.env.example` | les variables à définir |
