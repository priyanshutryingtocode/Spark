CREATE TABLE IF NOT EXISTS run_candidate_controls (
    id UUID PRIMARY KEY,
    owner_id UUID,
    run_id UUID NOT NULL REFERENCES match_runs(id) ON DELETE CASCADE,
    candidate_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('creator', 'prospect')),
    action TEXT NOT NULL CHECK (action IN ('pinned', 'excluded')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS run_candidate_controls_owner_run_candidate_idx
    ON run_candidate_controls (
        COALESCE(owner_id, '00000000-0000-0000-0000-000000000000'::UUID),
        run_id,
        candidate_id
    );
