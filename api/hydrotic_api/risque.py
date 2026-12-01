"""Moteur de risque sans capteurs (cahier des charges §4.6).

Niveau affiché = le plus élevé entre :
  - la prévision du jour et du lendemain : modèle entraîné (table `prediction`) s'il existe, sinon seuils sur
    la pluie Open-Meteo (pluie du jour + pluie des 2 jours précédents, sol saturé) ;
  - l'alerte imminente (0 à 6 h) : pluie horaire prévue par Open-Meteo et par Chronos-Bolt (Hugging Face) ;
  - le niveau saisi par un agent ;
  - le terrain : au moins SIGNALEMENTS_ORANGE signalements confirmés dans l'heure → au moins orange.
Le rouge n'est jamais donné par le calcul seul : il est proposé aux agents (« rougeAValider »), qui le valident.
Un SOS actif dans une zone la met en rouge sur le tableau de bord des autorités seulement.
Toutes les valeurs sont des valeurs de départ, à calibrer avec l'historique, la SODEXAM et l'ONPC.
"""
from datetime import date, datetime, timedelta, timezone

import psycopg

from .pluie import PluieIndisponible, pluie_zone

NIVEAUX = ("vert", "jaune", "orange", "rouge")
VERSION = "seuils-v1"
# Probabilité à partir de laquelle on passe en jaune, orange, rouge (<20 %, 20-40 %, 40-70 %, >70 %).
SEUILS = (0.20, 0.40, 0.70)
# Poids de la pluie du jour, de la veille et de l'avant-veille (un sol déjà mouillé absorbe moins).
POIDS = (1.0, 0.5, 0.25)
# Indice de pluie (mm pondérés) correspondant à une probabilité de 100 %.
PLUIE_REFERENCE_MM = 100.0
SIGNALEMENTS_ORANGE = 3
# Pluie cumulée sur les 6 prochaines heures (mm) : jaune, orange, rouge proposé. Orages tropicaux, à calibrer.
SEUILS_6H_MM = (15.0, 30.0, 50.0)
# Au-delà, une prévision horaire ou un modèle sont trop anciens pour être utilisés.
FRAICHEUR = timedelta(hours=6)


def plus_eleve(*niveaux: str | None) -> str:
    return max((n for n in niveaux if n), key=NIVEAUX.index, default="vert")


def indice_pluie(mm_par_jour: dict[date, float], jour: date) -> float:
    return sum(poids * mm_par_jour.get(jour - timedelta(days=i), 0.0) for i, poids in enumerate(POIDS))


def probabilite(indice: float) -> float:
    return round(min(1.0, max(0.0, indice / PLUIE_REFERENCE_MM)), 2)


def niveau_de(probabilite_: float) -> str:
    return NIVEAUX[sum(probabilite_ >= s for s in SEUILS)]


def plafonne(brut: str) -> dict:
    """Le rouge calculé est seulement proposé aux agents : le niveau automatique s'arrête à orange."""
    return {"niveau": "orange" if brut == "rouge" else brut, "rougeAValider": brut == "rouge"}


def prevision_pluie(mm_par_jour: dict[date, float], jour: date) -> dict:
    """Prévision calculée pour un jour ; le rouge est seulement proposé (plafonné à orange)."""
    p = probabilite(indice_pluie(mm_par_jour, jour))
    return {"probabilite": p, **plafonne(niveau_de(p))}


def niveau_6h(mm: float) -> str:
    return NIVEAUX[sum(mm >= s for s in SEUILS_6H_MM)]


def imminent(db: psycopg.Connection, zone_id: str, maintenant: datetime) -> dict | None:
    """Pluie des 6 prochaines heures : Open-Meteo et Chronos ; le plus fort des deux compte."""
    lignes = db.execute(
        """SELECT source, sum(mm) AS mm, sum(mm_haut) AS haut, max(maj_le) AS maj FROM pluie_horaire
           WHERE zone_id = %s AND heure > %s AND heure <= %s GROUP BY source""",
        (zone_id, maintenant, maintenant + timedelta(hours=6)),
    ).fetchall()
    sources = {l["source"]: l for l in lignes if l["maj"] > maintenant - FRAICHEUR}
    if not sources:
        return None
    om, ch = sources.get("open-meteo"), sources.get("chronos")
    cumul = max(float(l["mm"]) for l in sources.values())
    return {
        "openMeteoMm": round(float(om["mm"]), 1) if om else None,
        "chronosMm": round(float(ch["mm"]), 1) if ch else None,
        "chronosHautMm": round(float(ch["haut"]), 1) if ch and ch["haut"] is not None else None,
        **plafonne(niveau_6h(cumul)),
    }


def _prediction_modele(db: psycopg.Connection, zone_id: str, jour: date, maintenant: datetime) -> dict | None:
    ligne = db.execute(
        "SELECT probabilite, version_modele, maj_le FROM prediction WHERE zone_id = %s AND jour = %s",
        (zone_id, jour),
    ).fetchone()
    if ligne is None or ligne["maj_le"] < maintenant - FRAICHEUR:
        return None
    p = float(ligne["probabilite"])
    return {"probabilite": p, **plafonne(niveau_de(p)), "version": ligne["version_modele"]}


def _niveau_agent(db: psycopg.Connection, zone_id: str, jour: date) -> str | None:
    ligne = db.execute(
        "SELECT niveau FROM prevision WHERE zone_id = %s AND jour <= %s ORDER BY jour DESC LIMIT 1",
        (zone_id, jour),
    ).fetchone()
    return ligne["niveau"] if ligne else None


def _confirmes_dans_l_heure(db: psycopg.Connection, zone_id: str) -> int:
    """Signalements confirmés créés ou reconfirmés (« oui ») dans la dernière heure."""
    return db.execute(
        """SELECT count(*) AS n FROM signalement s
           WHERE s.zone_id = %s AND s.statut = 'CONFIRME'
             AND (s.cree_le > now() - interval '1 hour'
                  OR EXISTS (SELECT 1 FROM confirmation c WHERE c.signalement_id = s.id
                             AND c.reponse = 'oui' AND c.cree_le > now() - interval '1 hour'))""",
        (zone_id,),
    ).fetchone()["n"]


def sos_actifs(db: psycopg.Connection, zone_id: str) -> int:
    """SOS non secourus dont la position est dans le contour de la zone."""
    return db.execute(
        """SELECT count(*) AS n FROM sos s JOIN zone z ON z.id = %s
           WHERE s.statut <> 'SECOURU' AND s.position IS NOT NULL
             AND ST_Within(s.position::geometry, z.contour::geometry)""",
        (zone_id,),
    ).fetchone()["n"]


def risque_zone(db: psycopg.Connection, zone_id: str, maintenant: datetime | None = None) -> dict:
    """Niveau d'aujourd'hui et de demain, avec le détail de chaque source."""
    maintenant = maintenant or datetime.now(timezone.utc)
    aujourdhui, demain = maintenant.date(), maintenant.date() + timedelta(days=1)

    modele = {c: _prediction_modele(db, zone_id, j, maintenant) for c, j in (("aujourdhui", aujourdhui), ("demain", demain))}
    try:
        pluie = pluie_zone(db, zone_id, maintenant)
        mm = {date.fromisoformat(j["jour"]): j["mm"] for j in pluie["jours"]}
        calcul = {"aujourdhui": prevision_pluie(mm, aujourdhui), "demain": prevision_pluie(mm, demain), "version": VERSION}
    except PluieIndisponible:
        calcul = None  # Open-Meteo et cache indisponibles : le niveau repose sur les agents et le terrain.
    # Le modèle entraîné, quand il a tourné récemment pour les deux jours, remplace les seuils.
    if all(modele.values()):
        calcul = {**modele, "version": modele["aujourdhui"]["version"]}
    six_heures = imminent(db, zone_id, maintenant)

    agent = {"aujourdhui": _niveau_agent(db, zone_id, aujourdhui), "demain": _niveau_agent(db, zone_id, demain)}
    confirmes = _confirmes_dans_l_heure(db, zone_id)
    terrain = "orange" if confirmes >= SIGNALEMENTS_ORANGE else None

    # Rouge proposé par le calcul et pas encore fixé par un agent.
    rouge_imminent = bool(six_heures and six_heures["rougeAValider"]) and agent["aujourdhui"] != "rouge"
    rouge_prevu = bool(calcul) and any(
        calcul[c]["rougeAValider"] and agent[c] != "rouge" for c in ("aujourdhui", "demain")
    )

    def calcule(cle: str) -> str | None:
        return calcul[cle]["niveau"] if calcul else None

    return {
        "aujourdhui": plus_eleve(calcule("aujourdhui"), agent["aujourdhui"], terrain,
                                 six_heures["niveau"] if six_heures else None),
        "demain": plus_eleve(calcule("demain"), agent["demain"]),
        "rougeAValider": rouge_imminent or rouge_prevu,
        "sources": {
            "calcul": calcul,
            "imminent": six_heures,
            "agent": agent,
            "terrain": {"confirmesDerniereHeure": confirmes, "seuil": SIGNALEMENTS_ORANGE, "niveau": terrain},
        },
    }
