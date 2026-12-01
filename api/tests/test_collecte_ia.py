"""Phase 2 : collecte planifiée, Chronos (prévision à 6 h), modèle entraîné, étiquettes, supervision."""
import pickle
from datetime import date, datetime, timedelta, timezone

import httpx
import psycopg
import pytest

from conftest import URL, jeton
from hydrotic_api import collecte
from hydrotic_api.ia import predire_modele, prevoir_chronos, variables

MAINTENANT = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)


class FauxModele:
    """Remplace le modèle scikit-learn : 80 % d'inondation partout."""

    def predict_proba(self, lignes):
        return [[0.2, 0.8] for _ in lignes]


def auth(sub: str) -> dict:
    return {"Authorization": f"Bearer {jeton(sub)}"}


def agent(sub: str) -> dict:
    with psycopg.connect(URL) as c:
        c.execute("""INSERT INTO utilisateur (id, role, prenom) VALUES (%s, 'AGENT', 'Agent')
                     ON CONFLICT (id) DO UPDATE SET role = 'AGENT'""", (sub,))
    return auth(sub)


@pytest.fixture
def base(monkeypatch):
    jours = [MAINTENANT.date() + timedelta(days=d) for d in range(-14, 3)]
    heures = [MAINTENANT + timedelta(hours=h) for h in range(-7 * 24 + 1, 49)]
    monkeypatch.setattr(collecte, "pluie_quotidienne", lambda z: [(j, 2.0) for j in jours])
    monkeypatch.setattr(collecte, "pluie_horaire", lambda z: [(h, 0.5) for h in heures])
    monkeypatch.setattr(collecte, "debit", lambda z: [(MAINTENANT.date(), 120.0)])
    with psycopg.connect(URL, row_factory=psycopg.rows.dict_row) as c:
        yield c
        for table in ("prediction", "modele", "pluie_horaire", "debit", "observation", "evenement", "collecte"):
            c.execute(f"DELETE FROM {table}")
        c.execute("DELETE FROM signalement WHERE id LIKE 'ia-%'")
        c.commit()


def test_variables_cumuls_et_saison():
    j = date(2026, 6, 17)
    v = variables({j: 10, j - timedelta(days=1): 5, j - timedelta(days=6): 1}, j, 1)
    assert v[:6] == [10, 5, 0, 15, 16, 10]
    assert v[-1] == 1.0


def test_collecte_journal_et_copie_locale(base, monkeypatch):
    bilan = collecte.collecter(base, MAINTENANT)
    assert bilan["pluie"] == "ok" and bilan["debit"] == "ok"
    assert base.execute("SELECT count(*) AS n FROM pluie_horaire WHERE source = 'open-meteo'").fetchone()["n"] == 2 * 216
    assert base.execute("SELECT count(*) AS n FROM debit").fetchone()["n"] == 2

    # GloFAS en panne : la pluie continue, le débit déjà collecté reste en base.
    def panne(z):
        raise httpx.ConnectError("hors service")
    monkeypatch.setattr(collecte, "debit", panne)
    assert collecte.collecter(base, MAINTENANT)["debit"] == "erreur"
    assert base.execute("SELECT count(*) AS n FROM debit").fetchone()["n"] == 2


def test_etiquettes_tirees_des_signalements(base):
    for i in range(3):
        base.execute("INSERT INTO signalement (id, zone_id, rue, statut) VALUES (%s, 'treichville', 'Avenue 21', 'CONFIRME')",
                     (f"ia-{i}",))
    base.commit()
    assert collecte.etiquettes_signalements(base) >= 1
    e = base.execute("SELECT source, inondation FROM evenement WHERE zone_id = 'treichville'").fetchone()
    assert (e["source"], e["inondation"]) == ("signalements", True)


def test_chronos_alimente_l_alerte_imminente(base, client):
    collecte.collecter(base, MAINTENANT)
    # Faux Chronos : 6 mm par heure, soit 36 mm en 6 h → orange.
    r = prevoir_chronos(base, lambda serie, h: ([6.0] * h, [9.0] * h), MAINTENANT)
    assert r["statut"] == "ok"
    risque = client.get("/api/zones/palmeraie/risque").json()
    assert risque["sources"]["imminent"]["chronosMm"] == 36.0
    assert risque["sources"]["imminent"]["chronosHautMm"] == 54.0
    assert risque["aujourdhui"] in ("orange", "rouge")


def test_modele_entraine_remplace_les_seuils(base, client):
    collecte.collecter(base, MAINTENANT)
    base.execute("INSERT INTO modele (version, type, metriques, binaire) VALUES ('rf-test', 'random_forest', '{}', %s)",
                 (pickle.dumps(FauxModele()),))
    base.commit()
    assert predire_modele(base, MAINTENANT)["version"] == "rf-test"
    calcul = client.get("/api/zones/treichville/risque").json()["sources"]["calcul"]
    assert calcul["version"] == "rf-test"
    assert calcul["demain"]["probabilite"] == 0.8
    assert (calcul["demain"]["niveau"], calcul["demain"]["rougeAValider"]) == ("orange", True)


def test_etiquettes_et_supervision_reservees_aux_agents(base, client):
    assert client.get("/api/agent/evenements", headers=auth("user_curieux_ia")).status_code == 403
    entete = agent("user_agent_ia")
    r = client.post("/api/agent/evenements", headers=entete,
                    json={"zoneId": "treichville", "jour": "2024-06-14", "source": "presse", "description": "Pluies du 14 juin"})
    assert r.status_code == 201
    assert client.get("/api/agent/evenements", headers=entete).json()[0]["jour"] == "2024-06-14"
    assert client.post("/api/agent/evenements", headers=entete,
                       json={"zoneId": "inconnue", "jour": "2024-06-14"}).status_code == 404

    collecte.collecter(base, MAINTENANT)
    s = client.get("/api/agent/supervision", headers=entete).json()
    assert s["taches"]["pluie"]["statut"] == "ok"
    assert s["etiquettes"] >= 1 and s["modele"] is None
