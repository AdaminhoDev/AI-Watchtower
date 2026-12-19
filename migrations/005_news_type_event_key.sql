-- 005_news_type_event_key.sql : type de nouvelle et fusion par clé d'événement (bilan de la phase 3).

-- Type de nouvelle renvoyé par le LLM. Le code plafonne la note selon le type :
-- une suite (follow_up) vaut 3 au plus, une analyse 2 au plus. NULL : trié avant cette
-- migration, ou événement de règle.
ALTER TABLE events ADD COLUMN news_type TEXT
  CHECK (news_type IN ('announcement', 'follow_up', 'analysis'));

-- Clé normalisée produite par le LLM (ex. 'openai:gpt-6.3-astra:launch'). Deux événements de
-- la même entreprise, avec la même clé, à moins de 48 h d'écart, sont un seul événement : le
-- plus récent est fusionné dans le plus ancien.
ALTER TABLE events ADD COLUMN event_key TEXT;

-- Événement fusionné dans un autre : ses articles ont été déplacés, il n'est plus ni alerté,
-- ni repris dans les résumés, ni candidat au regroupement. On le garde pour la traçabilité
-- (note brute, type, clé) et pour l'évaluation du tri.
ALTER TABLE events ADD COLUMN merged_into BIGINT REFERENCES events(id) ON DELETE SET NULL;

CREATE INDEX events_company_event_key ON events (company, event_key, first_seen DESC)
  WHERE event_key IS NOT NULL AND merged_into IS NULL;
