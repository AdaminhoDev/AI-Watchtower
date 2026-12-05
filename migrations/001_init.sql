-- 001_init.sql : schéma initial.
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE events (
  id            BIGSERIAL PRIMARY KEY,
  company       TEXT NOT NULL,
  category      TEXT,
  importance    SMALLINT CHECK (importance BETWEEN 1 AND 5),
  summary_fr    TEXT,
  is_rumor      BOOLEAN NOT NULL DEFAULT FALSE,
  triggered_by  TEXT,                 -- 'rule:<nom>' | 'llm' | NULL (pas encore trié)
  centroid      vector(384),
  source_count  INT NOT NULL DEFAULT 1,
  first_seen    TIMESTAMPTZ NOT NULL,
  last_seen     TIMESTAMPTZ NOT NULL,
  triaged_at    TIMESTAMPTZ
);

CREATE TABLE articles (
  id           BIGSERIAL PRIMARY KEY,
  url          TEXT NOT NULL,
  url_hash     TEXT NOT NULL UNIQUE,
  title        TEXT NOT NULL,
  content      TEXT,
  source       TEXT NOT NULL,
  source_type  TEXT NOT NULL
               CHECK (source_type IN ('official', 'filing', 'press', 'community', 'status', 'release')),
  published_at TIMESTAMPTZ,
  fetched_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  embedding    vector(384),
  event_id     BIGINT REFERENCES events(id) ON DELETE SET NULL
);

CREATE TABLE price_snapshots (
  ticker      TEXT NOT NULL,
  ts          TIMESTAMPTZ NOT NULL,
  price       NUMERIC NOT NULL,
  prev_close  NUMERIC,
  PRIMARY KEY (ticker, ts)
);

CREATE TABLE notifications (
  id        BIGSERIAL PRIMARY KEY,
  kind      TEXT NOT NULL CHECK (kind IN ('instant', 'daily', 'weekly')),
  event_id  BIGINT REFERENCES events(id) ON DELETE SET NULL,
  dedup_key TEXT NOT NULL UNIQUE,   -- ex. 'instant:event:123', 'price:NVDA:down:2026-12-07'
  sent_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE runs (
  id          BIGSERIAL PRIMARY KEY,
  started_at  TIMESTAMPTZ NOT NULL,
  finished_at TIMESTAMPTZ,
  stats       JSONB                 -- nb d'articles par collecteur, appels LLM, erreurs…
);

-- Recherche du plus proche voisin (similarité cosinus) pour la déduplication sémantique.
CREATE INDEX articles_embedding_hnsw ON articles USING hnsw (embedding vector_cosine_ops);
CREATE INDEX events_centroid_hnsw    ON events   USING hnsw (centroid vector_cosine_ops);

-- Fenêtre de 48 h par entreprise, digests, jointures.
CREATE INDEX events_company_last_seen ON events (company, last_seen DESC);
CREATE INDEX events_importance_last_seen ON events (importance, last_seen DESC);
CREATE INDEX articles_event_id ON articles (event_id);
CREATE INDEX articles_fetched_at ON articles (fetched_at);
CREATE INDEX notifications_event_id ON notifications (event_id);
