"""Micro-API d'administration : pilote les conteneurs Docker étiquetés adminapi.managed=true."""

import json
import os
import re
import secrets
from typing import Literal

import requests
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

# ---- Configuration : tout vient de l'environnement ----------------------------------


def variable(nom):
    """Une variable d'environnement obligatoire : l'API refuse de démarrer sans elle."""
    valeur = os.environ.get(nom, "").strip()
    if not valeur:
        raise RuntimeError(f"variable d'environnement {nom} absente ou vide")
    return valeur


DOCKER_API_URL = variable("DOCKER_API_URL").rstrip("/")
NETBOX_URL = variable("NETBOX_URL").rstrip("/")
NETBOX_TOKEN = variable("NETBOX_TOKEN")
API_TOKEN_ADMIN = variable("API_TOKEN_ADMIN")
API_TOKEN_READER = variable("API_TOKEN_READER")
WEBHOOK_SECRET = variable("WEBHOOK_SECRET")

ETIQUETTE = "adminapi.managed"
CLUSTER = "docker-local"
DELAI = 10  # secondes, pour chaque appel sortant

# Redémarrages déclenchés par le webhook depuis le lancement de l'API (exposé par /metrics).
remediations = 0

# Un identifiant ou un nom Docker : jamais de « / », « ? » ou autre caractère
# qui changerait l'URL envoyée à l'API Docker.
FORMAT_IDENTIFIANT = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")

app = FastAPI(
    title="API d'administration de conteneurs",
    description="Pilote les conteneurs Docker étiquetés adminapi.managed=true "
    "et répercute leur état dans NetBox.",
    version="1.0.0",
)


# ---- Authentification --------------------------------------------------------------

# auto_error=False : c'est nous qui répondons 401, quel que soit le défaut de FastAPI.
porteur = HTTPBearer(auto_error=False, description="Token admin ou lecteur")


def role_appelant(identifiants: HTTPAuthorizationCredentials | None = Depends(porteur)):
    """Renvoie « admin » ou « lecteur » selon le token présenté, sinon 401."""
    jeton = identifiants.credentials if identifiants else ""
    # compare_digest : temps de comparaison constant, rien à deviner en chronométrant.
    if jeton and secrets.compare_digest(jeton.encode(), API_TOKEN_ADMIN.encode()):
        return "admin"
    if jeton and secrets.compare_digest(jeton.encode(), API_TOKEN_READER.encode()):
        return "lecteur"
    raise HTTPException(
        status_code=401,
        detail="token absent ou inconnu",
        headers={"WWW-Authenticate": "Bearer"},
    )


def exiger_admin(role: str = Depends(role_appelant)):
    """Les routes d'écriture : 403 pour un token valide qui n'est pas admin."""
    if role != "admin":
        raise HTTPException(status_code=403, detail="rôle admin requis")


LECTURE = [Depends(role_appelant)]
ECRITURE = [Depends(exiger_admin)]


def verifier_secret(x_webhook_secret: str | None = Header(default=None)):
    """Le webhook n'accepte que l'émetteur qui connaît le secret partagé, sinon 401."""
    recu = (x_webhook_secret or "").encode()
    if not recu or not secrets.compare_digest(recu, WEBHOOK_SECRET.encode()):
        raise HTTPException(status_code=401, detail="secret de webhook absent ou faux")


@app.exception_handler(RequestValidationError)
async def validation_apres_authentification(requete: Request, erreur: RequestValidationError):
    """FastAPI lit le corps avant de vérifier le token : un corps illisible donnerait 422
    à un appelant sans token. Sur les routes protégées, le token (ou le secret du webhook)
    est donc contrôlé d'abord."""
    try:
        if requete.url.path.startswith("/containers"):
            role = role_appelant(await porteur(requete))
            if requete.method != "GET":
                exiger_admin(role)
        elif requete.url.path == "/webhooks/alerts":
            verifier_secret(requete.headers.get("x-webhook-secret"))
    except HTTPException as refus:
        return JSONResponse(
            status_code=refus.status_code, content={"detail": refus.detail}, headers=refus.headers
        )
    return await request_validation_exception_handler(requete, erreur)


class Alerte(BaseModel):
    """Corps de POST /webhooks/alerts : un seul type d'alerte est connu."""

    alert: Literal["container_down"]
    container: str = Field(pattern=r"^[a-z][a-z0-9-]{1,30}$", examples=["web1"])


class Conteneur(BaseModel):
    id: str
    name: str
    image: str
    state: str


class ConteneurACreer(BaseModel):
    """Corps de POST /containers : un nom hors format ou une image hors allowlist donne 422."""

    name: str = Field(pattern=r"^[a-z][a-z0-9-]{1,30}$", examples=["web1"])
    image: Literal["nginx:alpine", "redis:alpine", "httpd:alpine"]


# ---- Accès à l'API Docker Engine ---------------------------------------------------


def docker(methode, chemin, delai=DELAI, **options):
    """Appelle l'API Docker. 502 si elle ne répond pas."""
    try:
        return requests.request(methode, DOCKER_API_URL + chemin, timeout=delai, **options)
    except requests.RequestException:
        raise HTTPException(status_code=502, detail="API Docker injoignable")


def erreur_docker(reponse):
    """Une réponse de Docker que l'on ne sait pas traiter devient un 502."""
    return HTTPException(
        status_code=502, detail=f"réponse inattendue de l'API Docker ({reponse.status_code})"
    )


def lister_geres():
    """Tous les conteneurs gérés, démarrés ou non."""
    filtres = json.dumps({"label": [f"{ETIQUETTE}=true"]})
    reponse = docker("GET", "/containers/json", params={"all": "true", "filters": filtres})
    if reponse.status_code != 200:
        raise erreur_docker(reponse)
    return [
        Conteneur(
            id=c["Id"],
            name=c["Names"][0].lstrip("/"),
            image=c["Image"],
            state=c["State"],
        )
        for c in reponse.json()
    ]


def lire_gere(identifiant):
    """Le conteneur géré désigné par son identifiant, ou 404 (inconnu ou non géré)."""
    introuvable = HTTPException(status_code=404, detail="conteneur inconnu ou non géré")
    if not FORMAT_IDENTIFIANT.match(identifiant):
        raise introuvable
    reponse = docker("GET", f"/containers/{identifiant}/json")
    if reponse.status_code == 404:
        raise introuvable
    if reponse.status_code != 200:
        raise erreur_docker(reponse)
    detail = reponse.json()
    etiquettes = detail["Config"].get("Labels") or {}
    if etiquettes.get(ETIQUETTE) != "true":
        raise introuvable
    return Conteneur(
        id=detail["Id"],
        name=detail["Name"].lstrip("/"),
        image=detail["Config"]["Image"],
        state=detail["State"]["Status"],
    )


def telecharger_image(image):
    """Récupère une image absente de la machine (image de l'allowlist uniquement)."""
    depot, _, tag = image.partition(":")
    reponse = docker("POST", "/images/create", delai=300, params={"fromImage": depot, "tag": tag})
    if reponse.status_code != 200:
        raise erreur_docker(reponse)


def creer_conteneur(nom, image):
    """Crée le conteneur étiqueté et renvoie son identifiant. 409 si le nom est pris."""
    corps = {"Image": image, "Labels": {ETIQUETTE: "true"}}
    reponse = docker("POST", "/containers/create", params={"name": nom}, json=corps)
    if reponse.status_code == 404:  # image absente : on la télécharge, puis on réessaie
        telecharger_image(image)
        reponse = docker("POST", "/containers/create", params={"name": nom}, json=corps)
    if reponse.status_code == 409:
        raise HTTPException(status_code=409, detail=f"le nom {nom} est déjà pris")
    if reponse.status_code != 201:
        raise erreur_docker(reponse)
    return reponse.json()["Id"]


def demarrer_conteneur(identifiant):
    """Démarre le conteneur. Renvoie False s'il tournait déjà."""
    reponse = docker("POST", f"/containers/{identifiant}/start")
    if reponse.status_code == 304:
        return False
    if reponse.status_code != 204:
        raise erreur_docker(reponse)
    return True


def arreter_conteneur(identifiant):
    """Arrête le conteneur. Renvoie False s'il était déjà arrêté."""
    reponse = docker("POST", f"/containers/{identifiant}/stop", delai=30, params={"t": 10})
    if reponse.status_code == 304:
        return False
    if reponse.status_code != 204:
        raise erreur_docker(reponse)
    return True


def supprimer_conteneur(identifiant):
    """Supprime le conteneur, même s'il tourne."""
    reponse = docker("DELETE", f"/containers/{identifiant}", delai=30, params={"force": "true"})
    if reponse.status_code not in (204, 404):
        raise erreur_docker(reponse)


# ---- Inventaire NetBox -------------------------------------------------------------


def netbox(methode, chemin, **options):
    """Appelle l'API NetBox. 502 si elle ne répond pas."""
    entetes = {"Authorization": f"Bearer {NETBOX_TOKEN}", "Accept": "application/json"}
    try:
        return requests.request(
            methode, f"{NETBOX_URL}/api{chemin}", headers=entetes, timeout=DELAI, **options
        )
    except requests.RequestException:
        raise HTTPException(status_code=502, detail="NetBox injoignable")


def netbox_ok(reponse, *codes):
    """Vérifie le code de NetBox, sinon 502."""
    if reponse.status_code not in codes:
        raise HTTPException(
            status_code=502, detail=f"réponse inattendue de NetBox ({reponse.status_code})"
        )
    return reponse


def chercher_un(chemin, **filtres):
    """Le premier objet NetBox qui correspond aux filtres, ou None."""
    resultats = netbox_ok(netbox("GET", chemin, params=filtres), 200).json()["results"]
    return resultats[0] if resultats else None


def id_cluster():
    """Identifiant du cluster docker-local, créé (avec son type) s'il n'existe pas encore."""
    cluster = chercher_un("/virtualization/clusters/", name=CLUSTER)
    if cluster:
        return cluster["id"]
    type_cluster = chercher_un("/virtualization/cluster-types/", slug="docker")
    if not type_cluster:
        type_cluster = netbox_ok(
            netbox("POST", "/virtualization/cluster-types/", json={"name": "Docker", "slug": "docker"}),
            201,
        ).json()
    corps = {"name": CLUSTER, "type": type_cluster["id"]}
    return netbox_ok(netbox("POST", "/virtualization/clusters/", json=corps), 201).json()["id"]


def machine_virtuelle(nom, cluster):
    return chercher_un("/virtualization/virtual-machines/", name=nom, cluster_id=cluster)


def inventorier(nom, statut):
    """Crée la machine virtuelle du conteneur, ou met à jour son statut (active / offline)."""
    cluster = id_cluster()
    machine = machine_virtuelle(nom, cluster)
    if machine is None:
        corps = {"name": nom, "cluster": cluster, "status": statut}
        netbox_ok(netbox("POST", "/virtualization/virtual-machines/", json=corps), 201)
    elif machine["status"]["value"] != statut:
        chemin = f"/virtualization/virtual-machines/{machine['id']}/"
        netbox_ok(netbox("PATCH", chemin, json={"status": statut}), 200)


def desinventorier(nom):
    """Supprime la machine virtuelle du conteneur, si elle existe."""
    machine = machine_virtuelle(nom, id_cluster())
    if machine:
        chemin = f"/virtualization/virtual-machines/{machine['id']}/"
        netbox_ok(netbox("DELETE", chemin), 204, 404)


# ---- Routes ------------------------------------------------------------------------

# Codes d'erreur déclarés dans la documentation (/docs, /openapi.json).
R401 = {401: {"description": "Token absent ou inconnu"}}
R403 = {403: {"description": "Token valide mais rôle insuffisant"}}
R404 = {404: {"description": "Conteneur inconnu ou non géré par l'API"}}
R409 = {409: {"description": "Conflit avec l'état actuel"}}
R502 = {502: {"description": "Docker ou NetBox injoignable"}}


@app.get("/health", tags=["supervision"], summary="Vérifie que l'API répond")
def sante():
    return {"status": "ok"}


@app.get(
    "/containers",
    tags=["conteneurs"],
    summary="Liste les conteneurs gérés",
    responses={**R401, **R502},
    dependencies=LECTURE,
    response_model=list[Conteneur],
)
def lister():
    return lister_geres()


@app.get(
    "/containers/{identifiant}",
    tags=["conteneurs"],
    summary="Détail d'un conteneur géré",
    responses={**R401, **R404, **R502},
    dependencies=LECTURE,
    response_model=Conteneur,
)
def lire(identifiant: str):
    return lire_gere(identifiant)


@app.post(
    "/containers",
    tags=["conteneurs"],
    summary="Crée et démarre un conteneur",
    responses={**R401, **R403, **R409, **R502},
    dependencies=ECRITURE,
    response_model=Conteneur,
    status_code=201,
)
def creer(demande: ConteneurACreer):
    identifiant = creer_conteneur(demande.name, demande.image)
    try:
        demarrer_conteneur(identifiant)
        inventorier(demande.name, "active")
    except HTTPException:
        supprimer_conteneur(identifiant)  # ni conteneur à moitié créé, ni conteneur hors inventaire
        raise
    return lire_gere(identifiant)


@app.post(
    "/containers/{identifiant}/stop",
    tags=["conteneurs"],
    summary="Arrête un conteneur",
    responses={**R401, **R403, **R404, **R409, **R502},
    dependencies=ECRITURE,
    response_model=Conteneur,
)
def arreter(identifiant: str):
    conteneur = lire_gere(identifiant)
    if not arreter_conteneur(conteneur.id):
        raise HTTPException(status_code=409, detail="le conteneur est déjà arrêté")
    inventorier(conteneur.name, "offline")
    return lire_gere(conteneur.id)


@app.post(
    "/containers/{identifiant}/start",
    tags=["conteneurs"],
    summary="Démarre un conteneur arrêté",
    responses={**R401, **R403, **R404, **R409, **R502},
    dependencies=ECRITURE,
    response_model=Conteneur,
)
def demarrer(identifiant: str):
    conteneur = lire_gere(identifiant)
    if not demarrer_conteneur(conteneur.id):
        raise HTTPException(status_code=409, detail="le conteneur tourne déjà")
    inventorier(conteneur.name, "active")
    return lire_gere(conteneur.id)


@app.delete(
    "/containers/{identifiant}",
    tags=["conteneurs"],
    summary="Supprime un conteneur",
    responses={**R401, **R403, **R404, **R502},
    dependencies=ECRITURE,
    status_code=204,
    response_class=Response,
)
def supprimer(identifiant: str):
    conteneur = lire_gere(identifiant)
    supprimer_conteneur(conteneur.id)
    desinventorier(conteneur.name)
    return Response(status_code=204)


@app.post(
    "/webhooks/alerts",
    tags=["webhooks"],
    summary="Reçoit une alerte et redémarre le conteneur visé",
    responses={
        401: {"description": "Secret de webhook absent ou faux"},
        **R404,
        **R502,
    },
    dependencies=[Depends(verifier_secret)],
    status_code=202,
)
def recevoir_alerte(alerte: Alerte):
    global remediations
    conteneur = lire_gere(alerte.container)
    # Docker résout aussi un début d'identifiant : on s'assure que c'est bien ce nom-là.
    if conteneur.name != alerte.container:
        raise HTTPException(status_code=404, detail="conteneur inconnu ou non géré")
    if conteneur.state == "running" or not demarrer_conteneur(conteneur.id):
        return {"container": conteneur.name, "action": "aucune, le conteneur tourne déjà"}
    remediations += 1
    inventorier(conteneur.name, "active")
    return {"container": conteneur.name, "action": "redémarré"}


@app.get(
    "/metrics",
    tags=["supervision"],
    summary="Métriques au format Prometheus",
    response_class=PlainTextResponse,
    responses=R502,
)
def metriques():
    # La gauge est recalculée à chaque appel, à partir de l'état réel dans Docker.
    # running et exited sont toujours présents, même à 0 ; les autres états s'ils existent.
    par_etat = {"running": 0, "exited": 0}
    for conteneur in lister_geres():
        par_etat[conteneur.state] = par_etat.get(conteneur.state, 0) + 1
    lignes = [
        "# HELP adminapi_containers Nombre de conteneurs gérés, par état.",
        "# TYPE adminapi_containers gauge",
    ]
    for etat, nombre in sorted(par_etat.items()):
        lignes.append(f'adminapi_containers{{state="{etat}"}} {nombre}')
    lignes += [
        "# HELP adminapi_remediations_total Redémarrages déclenchés par une alerte.",
        "# TYPE adminapi_remediations_total counter",
        f"adminapi_remediations_total {remediations}",
    ]
    return "\n".join(lignes) + "\n"
