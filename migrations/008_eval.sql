-- 008_eval.sql : évaluation du tri (`veille eval`) et entreprise selon le LLM (bilan de la phase 3).

-- Entreprise renvoyée par le LLM. La détection par le code (`company`) fait foi : celle-ci
-- ne sert qu'à compter les désaccords. NULL : trié avant cette migration, ou événement de règle.
ALTER TABLE events ADD COLUMN llm_company TEXT
  CHECK (llm_company IN ('nvidia', 'anthropic', 'openai', 'multiple'));

-- Notes données à la main pendant `veille eval`, une par événement.
-- `in_random` : l'événement fait partie de l'échantillon aléatoire. Il est enregistré au tirage,
-- avant la note (`rating` NULL), pour que l'échantillon reste le même d'une séance à l'autre.
-- L'échantillon des plafonnés n'est pas stocké : ce sont les événements dont les ajustements
-- contiennent `type_cap`.
CREATE TABLE eval_ratings (
  event_id   BIGINT PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
  rating     SMALLINT CHECK (rating BETWEEN 1 AND 5),
  in_random  BOOLEAN NOT NULL DEFAULT FALSE,
  drawn_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  rated_at   TIMESTAMPTZ
);
