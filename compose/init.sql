-- Open Brain schema for self-hosted PostgreSQL + pgvector
-- Adapted from @velo's k8s ConfigMap for our Docker Compose stack.
-- CHANGED vs upstream: vector dimension 1536 -> 1024 for bge-m3 embeddings.
-- If you swap embedding models, this file AND any existing rows must be rebuilt.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS thoughts (
    id BIGSERIAL PRIMARY KEY,
    content TEXT NOT NULL,
    embedding vector(1024),
    metadata JSONB DEFAULT '{}'::jsonb,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_thoughts_created_at ON thoughts (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_thoughts_metadata  ON thoughts USING GIN (metadata);

-- Dedup index recommended by the Obsidian Vault Import recipe.
-- The recipe writes a content_fingerprint field into metadata; we add a
-- unique index on it so re-imports collapse duplicates at the DB layer
-- regardless of the recipe's sync log.
CREATE UNIQUE INDEX IF NOT EXISTS thoughts_content_fingerprint_idx
    ON thoughts ((metadata->>'content_fingerprint'))
    WHERE metadata->>'content_fingerprint' IS NOT NULL;

-- match_thoughts function for vector similarity search.
-- Same signature as upstream except the vector dim.
CREATE OR REPLACE FUNCTION match_thoughts(
    query_embedding vector(1024),
    match_threshold FLOAT DEFAULT 0.5,
    match_count INT DEFAULT 10,
    filter JSONB DEFAULT '{}'::jsonb
)
RETURNS TABLE (
    id BIGINT,
    content TEXT,
    metadata JSONB,
    similarity FLOAT,
    created_at TIMESTAMP WITH TIME ZONE
)
LANGUAGE plpgsql
AS $$
BEGIN
    RETURN QUERY
    SELECT
        t.id,
        t.content,
        t.metadata,
        (1 - (t.embedding <=> query_embedding))::FLOAT AS similarity,
        t.created_at
    FROM thoughts t
    WHERE 1 - (t.embedding <=> query_embedding) >= match_threshold
    ORDER BY t.embedding <=> query_embedding
    LIMIT match_count;
END;
$$;

-- content_tsv for hybrid full-text search (required by index.ts hybrid search queries)
ALTER TABLE thoughts ADD COLUMN IF NOT EXISTS content_tsv tsvector
  GENERATED ALWAYS AS (to_tsvector('english', COALESCE(content, ''))) STORED;
CREATE INDEX IF NOT EXISTS idx_thoughts_content_tsv ON thoughts USING GIN (content_tsv);

-- query_log tracks tool invocations for failed_queries detection
CREATE TABLE IF NOT EXISTS query_log (
  id          BIGSERIAL PRIMARY KEY,
  tool        TEXT NOT NULL,
  params      JSONB,
  result_count INT,
  ran_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_query_log_ran_at ON query_log (ran_at DESC);
