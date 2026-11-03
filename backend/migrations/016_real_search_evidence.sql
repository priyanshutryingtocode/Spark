CREATE TABLE IF NOT EXISTS real_search_evidence (
    id BIGSERIAL PRIMARY KEY,
    corpus_kind TEXT NOT NULL CHECK (corpus_kind IN ('creator', 'prospect')),
    creator_account_id BIGINT REFERENCES real_creator_accounts(id) ON DELETE CASCADE,
    company_id BIGINT REFERENCES real_companies(id) ON DELETE CASCADE,
    creator_source_id BIGINT REFERENCES real_creator_sources(id) ON DELETE CASCADE,
    company_source_id BIGINT REFERENCES real_company_sources(id) ON DELETE CASCADE,
    evidence_key TEXT NOT NULL,
    evidence_type TEXT NOT NULL,
    source_provider TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    source_url TEXT,
    published_at TIMESTAMPTZ,
    observed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    confidence NUMERIC CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1),
    search_vector TSVECTOR GENERATED ALWAYS AS (
        to_tsvector('simple'::regconfig, COALESCE(title, '') || ' ' || COALESCE(body, ''))
    ) STORED,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (corpus_kind, evidence_key),
    CHECK (
        (corpus_kind = 'creator' AND creator_account_id IS NOT NULL AND company_id IS NULL
            AND creator_source_id IS NOT NULL AND company_source_id IS NULL)
        OR
        (corpus_kind = 'prospect' AND company_id IS NOT NULL AND creator_account_id IS NULL
            AND company_source_id IS NOT NULL AND creator_source_id IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS real_search_evidence_creator_idx
    ON real_search_evidence (creator_account_id, observed_at DESC)
    WHERE corpus_kind = 'creator';
CREATE INDEX IF NOT EXISTS real_search_evidence_company_idx
    ON real_search_evidence (company_id, observed_at DESC)
    WHERE corpus_kind = 'prospect';
CREATE INDEX IF NOT EXISTS real_search_evidence_vector_idx
    ON real_search_evidence USING GIN (search_vector);

INSERT INTO real_search_evidence (
    corpus_kind, creator_account_id, creator_source_id, evidence_key,
    evidence_type, source_provider, title, body, source_url, published_at, observed_at
)
SELECT
    'creator', c.account_id, c.source_id,
    'creator-content:' || c.account_id || ':' || s.provider || ':' || c.external_content_id,
    c.content_type, s.provider, COALESCE(c.title, ''), COALESCE(c.text, ''),
    COALESCE(c.content_url, s.source_url), c.published_at,
    COALESCE(s.observed_at, c.published_at, NOW())
FROM real_creator_content_items AS c
JOIN real_creator_sources AS s ON s.id = c.source_id
WHERE NULLIF(BTRIM(CONCAT_WS(' ', c.title, c.text)), '') IS NOT NULL
ON CONFLICT (corpus_kind, evidence_key) DO UPDATE SET
    creator_source_id = EXCLUDED.creator_source_id,
    evidence_type = EXCLUDED.evidence_type,
    source_provider = EXCLUDED.source_provider,
    title = EXCLUDED.title,
    body = EXCLUDED.body,
    source_url = EXCLUDED.source_url,
    published_at = EXCLUDED.published_at,
    observed_at = EXCLUDED.observed_at,
    updated_at = NOW();

INSERT INTO real_search_evidence (
    corpus_kind, company_id, company_source_id, evidence_key,
    evidence_type, source_provider, title, body, source_url, published_at, observed_at
)
SELECT
    'prospect', j.company_id, j.source_id,
    'company-job:' || j.company_id || ':' || s.provider || ':' || j.external_job_id,
    'job_posting', s.provider, COALESCE(j.title, ''),
    CONCAT_WS(' ', j.department, j.location, j.employment_type, j.raw_payload->>'description'),
    j.source_url, j.posted_at, COALESCE(j.last_seen_at, j.posted_at, NOW())
FROM real_company_job_postings AS j
JOIN real_company_sources AS s ON s.id = j.source_id
WHERE j.is_open
  AND NULLIF(BTRIM(CONCAT_WS(' ', j.title, j.department, j.location, j.raw_payload->>'description')), '') IS NOT NULL
ON CONFLICT (corpus_kind, evidence_key) DO UPDATE SET
    company_source_id = EXCLUDED.company_source_id,
    evidence_type = EXCLUDED.evidence_type,
    source_provider = EXCLUDED.source_provider,
    title = EXCLUDED.title,
    body = EXCLUDED.body,
    source_url = EXCLUDED.source_url,
    published_at = EXCLUDED.published_at,
    observed_at = EXCLUDED.observed_at,
    updated_at = NOW();

ALTER TABLE real_search_evidence ENABLE ROW LEVEL SECURITY;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON real_search_evidence FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON real_search_evidence FROM authenticated;
    END IF;
END $$;
