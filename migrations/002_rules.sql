-- 002_rules.sql : ce qu'il faut pour les événements déclenchés par une règle (phase 1).

-- Clé d'idempotence d'un événement de règle, ex. 'price:NVDA:down:2026-12-07' ou
-- 'filing:<url_hash>'. Une règle réévaluée à chaque exécution ne crée jamais deux événements.
ALTER TABLE events ADD COLUMN rule_key TEXT UNIQUE;

-- Titre court de l'événement (titre de la notification, des résumés).
ALTER TABLE events ADD COLUMN title TEXT;

-- Lien source principal : toujours joint aux alertes, y compris pour un événement de cours,
-- qui n'est rattaché à aucun article.
ALTER TABLE events ADD COLUMN source_url TEXT;

-- Entreprises concernées par l'article (déduites de la source et des mots-clés).
ALTER TABLE articles ADD COLUMN companies TEXT[] NOT NULL DEFAULT '{}';

CREATE INDEX events_triggered_by_first_seen ON events (triggered_by, first_seen DESC);
