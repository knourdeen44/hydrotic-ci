"""Espace agents : niveaux de risque saisis, indicateurs du tableau de bord (D1)."""
from datetime import date, datetime, timezone
from typing import Literal

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..db import get_db
from ..utilisateurs import exiger_agent, nom_affiche
from ..risque import plus_eleve, risque_zone, sos_actifs

routeur = APIRouter(prefix="/api/agent", tags=["agents"])
FENETRE_SIGNALEMENTS_H = 2


class Prevision(BaseModel):
    zoneId: str
    jour: date
    niveau: Literal["vert", "jaune", "orange", "rouge"]
    probabilite: float | None = None


@routeur.put("/previsions")
def fixer_niveau(corps: Prevision, agent: dict = Depends(exiger_agent), db: psycopg.Connection = Depends(get_db)) -> dict:
    """Niveau de risque d'une zone pour un jour (pas de modèle de prévision avant la phase 4)."""
    if db.execute("SELECT 1 FROM zone WHERE id = %s", (corps.zoneId,)).fetchone() is None:
        raise HTTPException(404, "Zone inconnue")
    p = db.execute(
        """INSERT INTO prevision (zone_id, jour, niveau, probabilite, version_modele, maj_le, maj_par)
           VALUES (%s, %s, %s, %s, 'saisie agent', now(), %s)
           ON CONFLICT (zone_id, jour) DO UPDATE SET niveau = EXCLUDED.niveau, probabilite = EXCLUDED.probabilite,
             version_modele = EXCLUDED.version_modele, maj_le = now(), maj_par = EXCLUDED.maj_par
           RETURNING zone_id, jour, niveau, maj_le""",
        (corps.zoneId, corps.jour, corps.niveau, corps.probabilite, agent["id"]),
    ).fetchone()
    db.commit()
    return {"zoneId": p["zone_id"], "jour": p["jour"].isoformat(), "niveau": p["niveau"], "majLe": p["maj_le"].isoformat()}


@routeur.get("/tableau")
def tableau(agent: dict = Depends(exiger_agent), db: psycopg.Connection = Depends(get_db)) -> dict:
    """Chiffres de la vue d'ensemble (la mise en forme des textes reste côté tableau de bord)."""
    maintenant = datetime.now(timezone.utc)
    zones = [z["id"] for z in db.execute("SELECT id FROM zone").fetchall()]
    niveaux, rouges_a_valider = {}, []
    for zone_id in zones:
        # Niveau retenu : le plus élevé entre aujourd'hui et demain ; un SOS actif met la zone en rouge
        # ici seulement (pas d'alerte automatique aux habitants).
        r = risque_zone(db, zone_id, maintenant)
        niveaux[zone_id] = plus_eleve(r["aujourdhui"], r["demain"], "rouge" if sos_actifs(db, zone_id) else None)
        if r["rougeAValider"]:
            rouges_a_valider.append(zone_id)
    en_alerte = {z: n for z, n in niveaux.items() if n in ("orange", "rouge")}
    sos = db.execute(
        """SELECT count(*) FILTER (WHERE statut <> 'SECOURU') AS actifs,
                  count(*) FILTER (WHERE statut = 'RECU') AS non_pris
           FROM sos""",
    ).fetchone()
    signalements = db.execute(
        f"""SELECT count(*) FILTER (WHERE statut = 'CONFIRME') AS confirmes, count(*) AS recus
            FROM signalement WHERE cree_le > now() - interval '{FENETRE_SIGNALEMENTS_H} hours'""",
    ).fetchone()
    attente = db.execute("SELECT count(*) AS n FROM alerte WHERE statut = 'EN_ATTENTE'").fetchone()["n"]
    return {
        "majLe": maintenant.isoformat(),
        "agent": {"nom": nom_affiche(agent), "service": agent["service"]},
        "zonesEnAlerte": {
            "n": len(en_alerte),
            "total": len(zones),
            "parNiveau": {n: list(en_alerte.values()).count(n) for n in ("rouge", "orange")},
            "rougeAValider": rouges_a_valider,
        },
        "sos": {"actifs": sos["actifs"], "nonPrisEnCharge": sos["non_pris"]},
        "signalements": {"confirmes": signalements["confirmes"], "recus": signalements["recus"],
                         "fenetreHeures": FENETRE_SIGNALEMENTS_H},
        # Taux de remise des alertes : connu quand l'envoi réel existera (phase 3).
        "alertesDelivrees": None,
        "badges": {"alertes": attente, "sos": sos["non_pris"]},
    }


# Étiquettes d'inondation (entraînement du modèle) ---------------------------------------------

class Evenement(BaseModel):
    zoneId: str
    jour: date
    inondation: bool = True
    description: str | None = Field(default=None, max_length=300)
    source: Literal["agent", "presse", "onpc"] = "agent"


def _evenement(e: dict) -> dict:
    return {"id": e["id"], "zoneId": e["zone_id"], "jour": e["jour"].isoformat(), "inondation": e["inondation"],
            "description": e["description"], "source": e["source"]}


@routeur.get("/evenements")
def evenements(agent: dict = Depends(exiger_agent), db: psycopg.Connection = Depends(get_db)) -> list[dict]:
    """Inondations connues (étiquettes), les plus récentes d'abord."""
    lignes = db.execute(
        "SELECT id, zone_id, jour, inondation, description, source FROM evenement ORDER BY jour DESC, zone_id"
    ).fetchall()
    return [_evenement(e) for e in lignes]


@routeur.post("/evenements", status_code=201)
def ajouter_evenement(corps: Evenement, agent: dict = Depends(exiger_agent),
                      db: psycopg.Connection = Depends(get_db)) -> dict:
    """Ajoute (ou corrige) une inondation passée : une par zone, jour et source."""
    if db.execute("SELECT 1 FROM zone WHERE id = %s", (corps.zoneId,)).fetchone() is None:
        raise HTTPException(404, "Zone inconnue")
    e = db.execute(
        """INSERT INTO evenement (zone_id, jour, inondation, description, source, saisi_par)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (zone_id, jour, source) DO UPDATE SET inondation = EXCLUDED.inondation,
             description = EXCLUDED.description, saisi_par = EXCLUDED.saisi_par
           RETURNING id, zone_id, jour, inondation, description, source""",
        (corps.zoneId, corps.jour, corps.inondation, corps.description, corps.source, agent["id"]),
    ).fetchone()
    db.commit()
    return _evenement(e)


# Supervision (D8) -----------------------------------------------------------------------------

@routeur.get("/supervision")
def supervision(agent: dict = Depends(exiger_agent), db: psycopg.Connection = Depends(get_db)) -> dict:
    """Dernière exécution de chaque tâche planifiée, modèle en service, nombre d'étiquettes."""
    taches = db.execute(
        """SELECT DISTINCT ON (tache) tache, fin, statut, detail FROM collecte ORDER BY tache, debut DESC"""
    ).fetchall()
    modele = db.execute("SELECT version, type, metriques, cree_le FROM modele ORDER BY cree_le DESC LIMIT 1").fetchone()
    etiquettes = db.execute("SELECT count(*) FILTER (WHERE inondation) AS n FROM evenement").fetchone()["n"]
    return {
        "taches": {t["tache"]: {"fin": t["fin"].isoformat(), "statut": t["statut"], "detail": t["detail"]}
                   for t in taches},
        "modele": modele and {"version": modele["version"], "type": modele["type"],
                              "metriques": modele["metriques"], "creeLe": modele["cree_le"].isoformat()},
        "etiquettes": etiquettes,
    }
