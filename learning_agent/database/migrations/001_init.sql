-- ARCH Learning Agent v0.1: начальная схема
CREATE TABLE kv (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE sources (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('chatgpt_export','local_file')),
  name TEXT NOT NULL,
  locator TEXT NOT NULL,                 -- путь относительно inbox
  sha256 TEXT NOT NULL DEFAULT '',       -- хеш файла; '' для папок
  allow_publish INTEGER NOT NULL DEFAULT 1 CHECK (allow_publish IN (0,1)),
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE (kind, locator, sha256)
);

CREATE TABLE ingestion_jobs (
  id INTEGER PRIMARY KEY,
  type TEXT NOT NULL CHECK (type IN ('import','process','full')),
  status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','failed')),
  params_json TEXT NOT NULL DEFAULT '{}',
  attempts INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  stats_json TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  started_at TEXT,
  finished_at TEXT
);
CREATE INDEX idx_jobs_status ON ingestion_jobs(status, id);

CREATE TABLE documents (
  id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE RESTRICT,
  source_key TEXT NOT NULL,              -- стабильный ключ: путь файла или chatgpt:<id>
  title TEXT NOT NULL DEFAULT '',
  content_sha256 TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1,
  text TEXT NOT NULL,
  origin_json TEXT NOT NULL DEFAULT '{}',
  restricted INTEGER NOT NULL DEFAULT 0 CHECK (restricted IN (0,1)),
  superseded INTEGER NOT NULL DEFAULT 0 CHECK (superseded IN (0,1)),
  status TEXT NOT NULL DEFAULT 'imported'
    CHECK (status IN ('imported','chunked','embedded','extracted','verified','failed')),
  attempts INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE UNIQUE INDEX uq_documents_live_sha ON documents(content_sha256) WHERE superseded = 0;
CREATE INDEX idx_documents_source_key ON documents(source_key, version);
CREATE INDEX idx_documents_status ON documents(status, superseded);

CREATE TABLE chunks (
  id INTEGER PRIMARY KEY,
  document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  idx INTEGER NOT NULL,
  text TEXT NOT NULL,
  text_sha256 TEXT NOT NULL,
  flagged INTEGER NOT NULL DEFAULT 0 CHECK (flagged IN (0,1)),
  flag_reason TEXT,
  category TEXT,
  extracted INTEGER NOT NULL DEFAULT 0 CHECK (extracted IN (0,1)),
  extract_attempts INTEGER NOT NULL DEFAULT 0,
  vector_id TEXT,
  UNIQUE (document_id, idx)
);
CREATE INDEX idx_chunks_pending_embed ON chunks(document_id) WHERE vector_id IS NULL;
CREATE INDEX idx_chunks_pending_extract ON chunks(document_id) WHERE extracted = 0;

CREATE TABLE embeddings (
  id INTEGER PRIMARY KEY,
  chunk_id INTEGER NOT NULL UNIQUE REFERENCES chunks(id) ON DELETE CASCADE,
  model TEXT NOT NULL,
  dim INTEGER NOT NULL,
  vector_id TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE knowledge_items (
  id INTEGER PRIMARY KEY,
  document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  chunk_id INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE,
  claim TEXT NOT NULL,
  quote TEXT NOT NULL,
  topic_key TEXT NOT NULL DEFAULT '',
  claim_hash TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'candidate'
    CHECK (status IN ('candidate','passed','rejected','conflict','published','withdrawn')),
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE (chunk_id, claim_hash)
);
CREATE INDEX idx_items_status ON knowledge_items(status, id);
CREATE INDEX idx_items_topic ON knowledge_items(topic_key) WHERE topic_key <> '';
CREATE INDEX idx_items_claim_hash ON knowledge_items(claim_hash);
CREATE INDEX idx_items_document ON knowledge_items(document_id);

CREATE TABLE reviews (
  id INTEGER PRIMARY KEY,
  knowledge_item_id INTEGER NOT NULL REFERENCES knowledge_items(id) ON DELETE CASCADE,
  check_name TEXT NOT NULL,
  passed INTEGER NOT NULL CHECK (passed IN (0,1)),
  detail TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX idx_reviews_item ON reviews(knowledge_item_id);

CREATE TABLE publications (
  id INTEGER PRIMARY KEY,
  knowledge_item_id INTEGER NOT NULL REFERENCES knowledge_items(id) ON DELETE CASCADE,
  mode TEXT NOT NULL CHECK (mode IN ('manual','auto')),
  gate_json TEXT NOT NULL,
  published_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  withdrawn_at TEXT
);
CREATE INDEX idx_publications_item ON publications(knowledge_item_id);

CREATE TABLE agent_runs (
  id INTEGER PRIMARY KEY,
  job_id INTEGER REFERENCES ingestion_jobs(id) ON DELETE SET NULL,
  agent TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('running','done','failed')),
  stats_json TEXT,
  error TEXT,
  started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  finished_at TEXT
);

CREATE TABLE task_events (
  id INTEGER PRIMARY KEY,
  job_id INTEGER REFERENCES ingestion_jobs(id) ON DELETE SET NULL,
  level TEXT NOT NULL CHECK (level IN ('info','warning','error')),
  event TEXT NOT NULL,
  detail_json TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX idx_events_job ON task_events(job_id, id);

CREATE TABLE checkpoints (
  id INTEGER PRIMARY KEY,
  job_id INTEGER NOT NULL REFERENCES ingestion_jobs(id) ON DELETE CASCADE,
  stage TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE (job_id, stage)
);
