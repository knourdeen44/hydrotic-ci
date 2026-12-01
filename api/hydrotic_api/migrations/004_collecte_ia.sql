-- Phase 2 : collecte planifiée, pluie horaire (Open-Meteo et Chronos), débit GloFAS,
-- étiquettes d'inondation, prédictions du modèle entraîné, journal des tâches.

-- Pluie heure par heure au centre de chaque quartier.
-- source : 'open-meteo' (observée ou prévue) ou 'chronos' (prévision IA à 6 h, Hugging Face).
CREATE TABLE pluie_horaire (
  zone_id   text NOT NULL REFERENCES zone (id),
  heure     timestamptz NOT NULL,
  source    text NOT NULL,
  mm        numeric(6, 2) NOT NULL,
  -- Chronos : quantile 90 % (scénario pluvieux).
  mm_haut   numeric(6, 2),
  prevision boolean NOT NULL DEFAULT false,
  maj_le    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (zone_id, heure, source)
);

-- Débit du cours d'eau le plus proche (Open-Meteo Flood API, modèle GloFAS), en m³/s.
CREATE TABLE debit (
  zone_id   text NOT NULL REFERENCES zone (id),
  jour      date NOT NULL,
  m3s       numeric(10, 2) NOT NULL,
  prevision boolean NOT NULL DEFAULT false,
  source    text NOT NULL DEFAULT 'glofas',
  maj_le    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (zone_id, jour, source)
);

-- Étiquettes : inondations connues (oui / non) par zone et par jour, pour entraîner le modèle.
-- source : 'agent', 'presse', 'onpc', 'signalements' (au moins 3 signalements confirmés le même jour).
CREATE TABLE evenement (
  id          text PRIMARY KEY DEFAULT gen_random_uuid()::text,
  zone_id     text NOT NULL REFERENCES zone (id),
  jour        date NOT NULL,
  inondation  boolean NOT NULL DEFAULT true,
  description text,
  source      text NOT NULL,
  saisi_par   text REFERENCES utilisateur (id),
  cree_le     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (zone_id, jour, source)
);

-- Modèle entraîné (Random Forest ou régression logistique), gardé en base avec ses mesures.
CREATE TABLE modele (
  version  text PRIMARY KEY,
  type     text NOT NULL,
  metriques jsonb NOT NULL,
  binaire  bytea NOT NULL,
  cree_le  timestamptz NOT NULL DEFAULT now()
);

-- Probabilité d'inondation calculée par le modèle entraîné (UML : Prediction).
CREATE TABLE prediction (
  zone_id        text NOT NULL REFERENCES zone (id),
  jour           date NOT NULL,
  probabilite    numeric(3, 2) NOT NULL,
  version_modele text NOT NULL,
  maj_le         timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (zone_id, jour)
);

-- Journal des tâches planifiées (écran D8 Supervision).
CREATE TABLE collecte (
  id     bigserial PRIMARY KEY,
  tache  text NOT NULL,
  debut  timestamptz NOT NULL DEFAULT now(),
  fin    timestamptz NOT NULL DEFAULT now(),
  statut text NOT NULL,
  detail text NOT NULL DEFAULT ''
);
CREATE INDEX collecte_tache ON collecte (tache, debut DESC);
