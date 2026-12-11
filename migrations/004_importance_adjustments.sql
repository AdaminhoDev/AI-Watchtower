-- 004_importance_adjustments.sql : traçabilité de la note d'importance (phase 3).

-- Ajustements appliqués par le code à la note brute du LLM (`llm_importance`), dans l'ordre :
-- 'official:+1', 'many_sources:+1', 'bonus_cap:4' (les bonus ne mènent jamais à 5),
-- 'rumor_cap:3'. Tableau vide : aucun ajustement. NULL : événement de règle, ou trié avant
-- cette migration (ajustements inconnus).
ALTER TABLE events ADD COLUMN importance_adjustments TEXT[];
