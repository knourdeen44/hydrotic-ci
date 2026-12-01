"""Collecte planifiée (toutes les heures, GitHub Actions) : pluie quotidienne et horaire (Open-Meteo),
débit des cours d'eau (Open-Meteo Flood API, modèle GloFAS), étiquettes tirées des signalements.

Neon garde la copie locale : si une source ne répond pas, les dernières valeurs connues restent utilisées.
Données : Open-Meteo.com (CC BY 4.0), GloFAS (Copernicus). Usage : uv run python -m hydrotic_api.collecte
"""
from datetime import date, datetime, timezone

import httpx
import psycopg

from .db import connexion
from .pluie import OPEN_METEO, SOURCE

FLOOD = "https://flood-api.open-meteo.com/v1/flood"
JOURS_PASSES, JOURS_A_VENIR = 14, 3
HEURES_PASSEES_J, HEURES_A_VENIR_J = 7, 2
DEBIT_PASSE_J, DEBIT_A_VENIR_J = 7, 7
# Au moins autant de signalements confirmés le même jour : la journée devient une étiquette « inondation ».
SIGNALEMENTS_ETIQUETTE = 3


def journal(db: psycopg.Connection, tache: str, debut: datetime, statut: str, detail: str = "") -> None:
    db.execute(
        "INSERT INTO collecte (tache, debut, fin, statut, detail) VALUES (%s, %s, now(), %s, %s)",
        (tache, debut, statut, detail[:500]),
    )
    db.commit()


def centres(db: psycopg.Connection) -> list[dict]:
    return db.execute(
        """SELECT id, ST_Y(c) AS lat, ST_X(c) AS lon
           FROM (SELECT id, ST_Centroid(contour::geometry) AS c FROM zone WHERE contour IS NOT NULL) z
           ORDER BY id"""
    ).fetchall()


def _get(url: str, params: dict) -> dict:
    r = httpx.get(url, params=params, timeout=20)
    r.raise_for_status()
    return r.json()


def _base(z: dict) -> dict:
    return {"latitude": round(z["lat"], 4), "longitude": round(z["lon"], 4), "timezone": "GMT"}


def pluie_quotidienne(z: dict) -> list[tuple[date, float]]:
    d = _get(OPEN_METEO, {**_base(z), "daily": "precipitation_sum",
                          "past_days": JOURS_PASSES, "forecast_days": JOURS_A_VENIR})["daily"]
    return [(date.fromisoformat(j), mm or 0.0) for j, mm in zip(d["time"], d["precipitation_sum"])]


def pluie_horaire(z: dict) -> list[tuple[datetime, float]]:
    h = _get(OPEN_METEO, {**_base(z), "hourly": "precipitation",
                          "past_days": HEURES_PASSEES_J, "forecast_days": HEURES_A_VENIR_J})["hourly"]
    return [(datetime.fromisoformat(t).replace(tzinfo=timezone.utc), mm or 0.0)
            for t, mm in zip(h["time"], h["precipitation"])]


def debit(z: dict) -> list[tuple[date, float]]:
    d = _get(FLOOD, {**_base(z), "daily": "river_discharge",
                     "past_days": DEBIT_PASSE_J, "forecast_days": DEBIT_A_VENIR_J})["daily"]
    # Hors réseau hydrographique GloFAS (lagune, mer) : pas de valeur.
    return [(date.fromisoformat(j), m3s) for j, m3s in zip(d["time"], d["river_discharge"]) if m3s is not None]


def _enregistrer_zone(db: psycopg.Connection, z: dict, maintenant: datetime) -> None:
    aujourdhui = maintenant.date()
    for jour, mm in pluie_quotidienne(z):
        db.execute(
            """INSERT INTO observation (zone_id, jour, pluie_mm, prevision, source, maj_le)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (zone_id, jour, source) DO UPDATE
                 SET pluie_mm = EXCLUDED.pluie_mm, prevision = EXCLUDED.prevision, maj_le = EXCLUDED.maj_le""",
            (z["id"], jour, mm, jour > aujourdhui, SOURCE, maintenant),
        )
    for heure, mm in pluie_horaire(z):
        db.execute(
            """INSERT INTO pluie_horaire (zone_id, heure, source, mm, prevision, maj_le)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (zone_id, heure, source) DO UPDATE
                 SET mm = EXCLUDED.mm, prevision = EXCLUDED.prevision, maj_le = EXCLUDED.maj_le""",
            (z["id"], heure, SOURCE, mm, heure > maintenant, maintenant),
        )


def _enregistrer_debit(db: psycopg.Connection, z: dict, maintenant: datetime) -> int:
    valeurs = debit(z)
    for jour, m3s in valeurs:
        db.execute(
            """INSERT INTO debit (zone_id, jour, m3s, prevision, maj_le) VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (zone_id, jour, source) DO UPDATE
                 SET m3s = EXCLUDED.m3s, prevision = EXCLUDED.prevision, maj_le = EXCLUDED.maj_le""",
            (z["id"], jour, m3s, jour > maintenant.date(), maintenant),
        )
    return len(valeurs)


def etiquettes_signalements(db: psycopg.Connection) -> int:
    """Jours avec au moins SIGNALEMENTS_ETIQUETTE signalements confirmés : étiquette « inondation »."""
    n = db.execute(
        """INSERT INTO evenement (zone_id, jour, inondation, description, source)
           SELECT zone_id, cree_le::date, true, count(*) || ' signalements confirmés', 'signalements'
           FROM signalement WHERE statut = 'CONFIRME'
           GROUP BY zone_id, cree_le::date HAVING count(*) >= %s
           ON CONFLICT (zone_id, jour, source) DO NOTHING""",
        (SIGNALEMENTS_ETIQUETTE,),
    ).rowcount
    db.commit()
    return n


def collecter(db: psycopg.Connection, maintenant: datetime | None = None) -> dict:
    """Une passe complète ; une source en panne n'arrête pas les autres."""
    maintenant = maintenant or datetime.now(timezone.utc)
    zones = centres(db)
    bilan = {}
    for tache, action in (("pluie", _enregistrer_zone), ("debit", _enregistrer_debit)):
        debut, erreurs, valeurs = datetime.now(timezone.utc), [], 0
        for z in zones:
            try:
                valeurs += action(db, z, maintenant) or 0
                db.commit()
            except (httpx.HTTPError, KeyError, ValueError) as e:
                db.rollback()
                erreurs.append(f"{z['id']} : {type(e).__name__}")
        statut = "ok" if not erreurs else ("erreur" if len(erreurs) == len(zones) else "partiel")
        detail = "; ".join(erreurs) or (f"{valeurs} valeurs" if tache == "debit" else f"{len(zones)} quartiers")
        journal(db, tache, debut, statut, detail)
        bilan[tache] = statut
    bilan["etiquettes"] = etiquettes_signalements(db)
    return bilan


if __name__ == "__main__":
    with connexion() as c:
        print("Collecte :", collecter(c))
