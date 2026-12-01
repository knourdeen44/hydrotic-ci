"""Prévision horaire de pluie à 6 h avec Chronos-Bolt (Hugging Face, amazon/chronos-bolt-small, Apache-2.0),
puis probabilités du modèle entraîné s'il existe. Tourne dans GitHub Actions (torch sur processeur).

Usage : DATABASE_URL=… python outils/prevoir_chronos.py   (dépendances : outils/requirements-ia.txt)
"""
import sys
from pathlib import Path

import torch
from chronos import BaseChronosPipeline

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hydrotic_api.db import connexion  # noqa: E402
from hydrotic_api.ia import MODELE_CHRONOS, predire_modele, prevoir_chronos  # noqa: E402


def main() -> None:
    pipeline = BaseChronosPipeline.from_pretrained(MODELE_CHRONOS, device_map="cpu", torch_dtype=torch.float32)

    def predire(serie: list[float], horizon: int) -> tuple[list[float], list[float]]:
        quantiles, _ = pipeline.predict_quantiles(
            context=torch.tensor(serie, dtype=torch.float32), prediction_length=horizon, quantile_levels=[0.5, 0.9]
        )
        return quantiles[0, :, 0].tolist(), quantiles[0, :, 1].tolist()

    with connexion() as db:
        print("Chronos :", prevoir_chronos(db, predire))
        print("Modèle :", predire_modele(db))


if __name__ == "__main__":
    main()
