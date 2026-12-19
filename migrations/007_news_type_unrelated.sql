-- 007_news_type_unrelated.sql : type « sans rapport » (bilan de la phase 3).

-- Article qui ne concerne pas vraiment l'entreprise détectée (simple mention, autre société,
-- outil tiers, opération promotionnelle) : importance plafonnée à 1 par le code.
ALTER TABLE events DROP CONSTRAINT events_news_type_check;
ALTER TABLE events ADD CONSTRAINT events_news_type_check
  CHECK (news_type IN ('announcement', 'follow_up', 'analysis', 'unrelated'));
