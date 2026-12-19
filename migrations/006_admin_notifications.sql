-- 006_admin_notifications.sql : messages à l'administrateur (bilan de la phase 3).

-- Un message par anomalie et par jour (clé 'admin:<anomalie>:<date de Paris>'), réservé comme
-- les alertes et les résumés : pas de rafale si l'anomalie dure.
ALTER TABLE notifications DROP CONSTRAINT notifications_kind_check;
ALTER TABLE notifications ADD CONSTRAINT notifications_kind_check
  CHECK (kind IN ('instant', 'daily', 'weekly', 'admin'));
