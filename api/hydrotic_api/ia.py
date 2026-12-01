"""IA de Hydrotic, sans dépendance lourde ici (torch et scikit-learn ne tournent que dans GitHub Actions).

1. Chronos-Bolt (Hugging Face, amazon/chronos-bolt-small, Apache-2.0) : pluie des 6 prochaines heures
   par quartier, à partir des 7 derniers jours de pluie horaire (outils/prevoir_chronos.py).
2. Modèle entraîné sur les étiquettes (Random Forest ou régression logistique, outils/entrainer.py) :
   probabilité d'inondation aujourd'hui et demain, écrite dans `prediction`.
Les variables sont calculées ici, de la même façon à l'entraînement et en production.
"""
import math
import pickle
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone

import psycopg

from .collecte import journal

MODELE_CHRONOS = "amazon/chronos-bolt-small"
HORIZON_H = 6
CONTEXTE_H = 7 * 24
CONTEXTE_MIN_H = 48

VARIABLES = ["pluie_j", "pluie_j1", "pluie_j2", "cumul_3j", "cumul_7j", "max_3j", "mois_sin", "mois_cos", "zone"]

# predire(serie, horizon) → (quantile 50 %, quantile 90 %), une valeur par heure.
Predire = Callable[[list[float], int], tuple[list[float], list[float]]]


# Chronos-Bolt : pluie à 6 h -----------------------------------------------------------------

def serie_horaire(db: psycopg.Connection, zone_id: str, maintenant: datetime) -> list[float]:
    lignes = db.execute(
        """SELECT mm FROM pluie_horaire WHERE zone_id = %s AND source = 'open-meteo'
             AND heure > %s AND heure <= %s ORDER BY heure""",
        (zone_id, maintenant - timedelta(hours=CONTEXTE_H), maintenant),
    ).fetchall()
    return [float(l["mm"]) for l in lignes]


def prevoir_chronos(db: psycopg.Connection, predire: Predire, maintenant: datetime | None = None) -> dict:
    maintenant = (maintenant or datetime.now(timezone.utc)).replace(minute=0, second=0, microsecond=0)
    debut, faites, ignorees = datetime.now(timezone.utc), [], []
    for z in db.execute("SELECT id FROM zone ORDER BY id").fetchall():
        serie = serie_horaire(db, z["id"], maintenant)
        if len(serie) < CONTEXTE_MIN_H:
            ignorees.append(z["id"])
            continue
        q50, q90 = predire(serie, HORIZON_H)
        for i, (mm, haut) in enumerate(zip(q50, q90), start=1):
            db.execute(
                """INSERT INTO pluie_horaire (zone_id, heure, source, mm, mm_haut, prevision, maj_le)
                   VALUES (%s, %s, 'chronos', %s, %s, true, now())
                   ON CONFLICT (zone_id, heure, source) DO UPDATE
                     SET mm = EXCLUDED.mm, mm_haut = EXCLUDED.mm_haut, maj_le = EXCLUDED.maj_le""",
                (z["id"], maintenant + timedelta(hours=i), round(max(0.0, mm), 2), round(max(0.0, haut), 2)),
            )
        faites.append(z["id"])
    db.commit()
    statut = "ok" if faites and not ignorees else ("partiel" if faites else "erreur")
    detail = f"{MODELE_CHRONOS} · {len(faites)} quartiers"
    if ignorees:
        detail += f" · historique horaire insuffisant : {', '.join(ignorees)}"
    journal(db, "chronos", debut, statut, detail)
    return {"statut": statut, "zones": faites}


# Modèle entraîné : probabilité d'inondation par jour ----------------------------------------

def variables(mm: dict[date, float], jour: date, zone_index: int) -> list[float]:
    """Cumuls de pluie sur 1, 3 et 7 jours, intensité maximale, saison, zone (cahier des charges §4.6)."""
    p = [mm.get(jour - timedelta(days=i), 0.0) for i in range(7)]
    angle = 2 * math.pi * jour.month / 12
    return [p[0], p[1], p[2], sum(p[:3]), sum(p), max(p[:3]), math.sin(angle), math.cos(angle), float(zone_index)]


def zones_indexees(db: psycopg.Connection) -> dict[str, int]:
    return {z["id"]: i for i, z in enumerate(db.execute("SELECT id FROM zone ORDER BY id").fetchall())}


def dernier_modele(db: psycopg.Connection) -> dict | None:
    return db.execute("SELECT version, type, metriques, binaire FROM modele ORDER BY cree_le DESC LIMIT 1").fetchone()


def predire_modele(db: psycopg.Connection, maintenant: datetime | None = None) -> dict:
    """Probabilités d'aujourd'hui et de demain avec le dernier modèle entraîné (s'il y en a un)."""
    maintenant = maintenant or datetime.now(timezone.utc)
    m = dernier_modele(db)
    if m is None:
        return {"statut": "aucun modèle"}
    debut = datetime.now(timezone.utc)
    # Modèle produit par outils/entrainer.py et stocké dans notre propre base.
    estimateur = pickle.loads(m["binaire"])
    aujourdhui = maintenant.date()
    for zone_id, index in zones_indexees(db).items():
        lignes = db.execute(
            "SELECT jour, pluie_mm FROM observation WHERE zone_id = %s AND source = 'open-meteo' AND jour BETWEEN %s AND %s",
            (zone_id, aujourdhui - timedelta(days=8), aujourdhui + timedelta(days=1)),
        ).fetchall()
        mm = {l["jour"]: float(l["pluie_mm"]) for l in lignes}
        for jour in (aujourdhui, aujourdhui + timedelta(days=1)):
            p = float(estimateur.predict_proba([variables(mm, jour, index)])[0][1])
            db.execute(
                """INSERT INTO prediction (zone_id, jour, probabilite, version_modele, maj_le)
                   VALUES (%s, %s, %s, %s, now())
                   ON CONFLICT (zone_id, jour) DO UPDATE SET probabilite = EXCLUDED.probabilite,
                     version_modele = EXCLUDED.version_modele, maj_le = EXCLUDED.maj_le""",
                (zone_id, jour, round(p, 2), m["version"]),
            )
    db.commit()
    journal(db, "modele", debut, "ok", f"{m['type']} {m['version']}")
    return {"statut": "ok", "version": m["version"]}
