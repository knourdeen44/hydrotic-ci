"""Entraîne le modèle d'inondation (cahier des charges §4.6) : Random Forest comparée à une régression
logistique, choisie sur le rappel (rater une inondation est le pire cas), puis la précision.

Pluie historique : Open-Meteo Historical Weather (réanalyse ERA5, gratuit). Étiquettes : table `evenement`
(les jours sans étiquette comptent comme « pas d'inondation »). Le modèle retenu est stocké dans `modele`.
Usage (GitHub Actions, chaque lundi) : DATABASE_URL=… python outils/entrainer.py
"""
import pickle
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import numpy as np
from psycopg.types.json import Jsonb
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import precision_score, recall_score
from sklearn.model_selection import StratifiedKFold, cross_val_predict
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hydrotic_api.collecte import centres, journal  # noqa: E402
from hydrotic_api.db import connexion  # noqa: E402
from hydrotic_api.ia import VARIABLES, variables, zones_indexees  # noqa: E402

ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
DEBUT = date(2015, 1, 1)
# En dessous, l'entraînement n'a pas de sens : il faut d'abord saisir des inondations passées.
POSITIFS_MIN = 10


def historique(zone: dict, fin: date) -> dict[date, float]:
    r = httpx.get(ARCHIVE, params={
        "latitude": round(zone["lat"], 4), "longitude": round(zone["lon"], 4), "timezone": "GMT",
        "start_date": DEBUT.isoformat(), "end_date": fin.isoformat(), "daily": "precipitation_sum",
    }, timeout=120)
    r.raise_for_status()
    d = r.json()["daily"]
    return {date.fromisoformat(j): mm or 0.0 for j, mm in zip(d["time"], d["precipitation_sum"])}


def jeu_de_donnees(db) -> tuple[np.ndarray, np.ndarray]:
    positifs = {(e["zone_id"], e["jour"]) for e in db.execute(
        "SELECT DISTINCT zone_id, jour FROM evenement WHERE inondation").fetchall()}
    index = zones_indexees(db)
    fin = datetime.now(timezone.utc).date() - timedelta(days=7)  # ERA5 : environ 5 jours de retard
    X, y = [], []
    for z in centres(db):
        mm = historique(z, fin)
        for jour in sorted(mm):
            if jour >= DEBUT + timedelta(days=7):
                X.append(variables(mm, jour, index[z["id"]]))
                y.append(int((z["id"], jour) in positifs))
    return np.array(X), np.array(y)


def main() -> None:
    debut = datetime.now(timezone.utc)
    with connexion() as db:
        X, y = jeu_de_donnees(db)
        n_pos = int(y.sum())
        if n_pos < POSITIFS_MIN:
            journal(db, "entrainement", debut, "partiel",
                    f"étiquettes insuffisantes : {n_pos} jours d'inondation (minimum {POSITIFS_MIN})")
            print(f"Étiquettes insuffisantes ({n_pos} < {POSITIFS_MIN}) : aucun modèle enregistré.")
            return
        candidats = {
            "random_forest": RandomForestClassifier(
                n_estimators=300, max_depth=6, class_weight="balanced", random_state=0, n_jobs=-1),
            "regression_logistique": make_pipeline(
                StandardScaler(), LogisticRegression(class_weight="balanced", max_iter=2000)),
        }
        cv = StratifiedKFold(n_splits=min(5, n_pos), shuffle=True, random_state=0)
        mesures = {}
        for nom, estimateur in candidats.items():
            proba = cross_val_predict(estimateur, X, y, cv=cv, method="predict_proba")[:, 1]
            pred = proba >= 0.5
            mesures[nom] = {"rappel": round(recall_score(y, pred), 3),
                            "precision": round(precision_score(y, pred, zero_division=0), 3)}
        retenu = max(mesures, key=lambda n: (mesures[n]["rappel"], mesures[n]["precision"]))
        estimateur = candidats[retenu].fit(X, y)
        version = f"{retenu}-{debut:%Y%m%d}"
        metriques = {"candidats": mesures, "jours": len(y), "inondations": n_pos, "variables": VARIABLES}
        db.execute(
            """INSERT INTO modele (version, type, metriques, binaire) VALUES (%s, %s, %s, %s)
               ON CONFLICT (version) DO UPDATE SET metriques = EXCLUDED.metriques, binaire = EXCLUDED.binaire,
                 cree_le = now()""",
            (version, retenu, Jsonb(metriques), pickle.dumps(estimateur)),
        )
        db.commit()
        journal(db, "entrainement", debut, "ok",
                f"{version} · rappel {mesures[retenu]['rappel']} · précision {mesures[retenu]['precision']}")
        print("Modèle retenu :", version, mesures)


if __name__ == "__main__":
    main()
