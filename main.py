"""Micro-API d'administration : pilote les conteneurs Docker étiquetés adminapi.managed=true."""

import json
import os
import re

import requests
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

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


# ---- Accès à l'API Docker Engine ---------------------------------------------------


def docker(methode, chemin, **options):
    """Appelle l'API Docker. 502 si elle ne répond pas."""
    try:
        return requests.request(methode, DOCKER_API_URL + chemin, timeout=DELAI, **options)
    except requests.RequestException:
        raise HTTPException(status_code=502, detail="API Docker injoignable")


def lister_geres():
    """Tous les conteneurs gérés, démarrés ou non."""
    filtres = json.dumps({"label": [f"{ETIQUETTE}=true"]})
    reponse = docker("GET", "/containers/json", params={"all": "true", "filters": filtres})
    if reponse.status_code != 200:
        raise HTTPException(status_code=502, detail="réponse inattendue de l'API Docker")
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
        raise HTTPException(status_code=502, detail="réponse inattendue de l'API Docker")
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
