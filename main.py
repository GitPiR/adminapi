"""Micro-API d'administration : pilote les conteneurs Docker étiquetés adminapi.managed=true."""

import json
import os
import re
from typing import Literal

import requests
from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field

# ---- Configuration : tout vient de l'environnement ----------------------------------

DOCKER_API_URL = os.environ["DOCKER_API_URL"].rstrip("/")

ETIQUETTE = "adminapi.managed"
DELAI = 10  # secondes, pour chaque appel sortant

# Un identifiant ou un nom Docker : jamais de « / », « ? » ou autre caractère
# qui changerait l'URL envoyée à l'API Docker.
FORMAT_IDENTIFIANT = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")

app = FastAPI(
    title="API d'administration de conteneurs",
    description="Pilote les conteneurs Docker étiquetés adminapi.managed=true "
    "et répercute leur état dans NetBox.",
    version="1.0.0",
)


class Conteneur(BaseModel):
    id: str
    name: str
    image: str
    state: str


class ConteneurACreer(BaseModel):
    """Corps de POST /containers : tout ce qui sort de ce cadre est refusé (422)."""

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


# ---- Routes ------------------------------------------------------------------------


@app.get("/health", tags=["supervision"], summary="Vérifie que l'API répond")
def sante():
    return {"status": "ok"}


@app.get(
    "/containers",
    tags=["conteneurs"],
    summary="Liste les conteneurs gérés",
    response_model=list[Conteneur],
)
def lister():
    return lister_geres()


@app.get(
    "/containers/{identifiant}",
    tags=["conteneurs"],
    summary="Détail d'un conteneur géré",
    response_model=Conteneur,
)
def lire(identifiant: str):
    return lire_gere(identifiant)


@app.post(
    "/containers",
    tags=["conteneurs"],
    summary="Crée et démarre un conteneur",
    response_model=Conteneur,
    status_code=201,
)
def creer(demande: ConteneurACreer):
    identifiant = creer_conteneur(demande.name, demande.image)
    try:
        demarrer_conteneur(identifiant)
    except HTTPException:
        supprimer_conteneur(identifiant)  # pas de conteneur à moitié créé
        raise
    return lire_gere(identifiant)


@app.post(
    "/containers/{identifiant}/stop",
    tags=["conteneurs"],
    summary="Arrête un conteneur",
    response_model=Conteneur,
)
def arreter(identifiant: str):
    conteneur = lire_gere(identifiant)
    if not arreter_conteneur(conteneur.id):
        raise HTTPException(status_code=409, detail="le conteneur est déjà arrêté")
    return lire_gere(conteneur.id)


@app.post(
    "/containers/{identifiant}/start",
    tags=["conteneurs"],
    summary="Démarre un conteneur arrêté",
    response_model=Conteneur,
)
def demarrer(identifiant: str):
    conteneur = lire_gere(identifiant)
    if not demarrer_conteneur(conteneur.id):
        raise HTTPException(status_code=409, detail="le conteneur tourne déjà")
    return lire_gere(conteneur.id)


@app.delete(
    "/containers/{identifiant}",
    tags=["conteneurs"],
    summary="Supprime un conteneur",
    status_code=204,
    response_class=Response,
)
def supprimer(identifiant: str):
    conteneur = lire_gere(identifiant)
    supprimer_conteneur(conteneur.id)
    return Response(status_code=204)
