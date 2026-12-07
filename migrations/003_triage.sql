-- 003_triage.sql : regroupement en événements et tri LLM (phase 2).

-- Importance renvoyée par le LLM, avant les ajustements faits dans le code (rumeur, source
-- officielle, nombre de sources). On la garde pour réajuster `importance` quand de nouvelles
-- sources rejoignent l'événement, sans rappeler le LLM.
ALTER TABLE events ADD COLUMN llm_importance SMALLINT CHECK (llm_importance BETWEEN 1 AND 5);

-- Événement créé pendant une exécution d'amorçage (première exécution sur une base vide) :
-- il sert de référence pour la déduplication mais n'est ni trié ni notifié.
ALTER TABLE events ADD COLUMN bootstrap BOOLEAN NOT NULL DEFAULT FALSE;

-- Événements encore à trier par le LLM, du plus ancien au plus récent.
CREATE INDEX events_untriaged ON events (first_seen)
  WHERE triggered_by IS NULL AND triaged_at IS NULL AND NOT bootstrap;
