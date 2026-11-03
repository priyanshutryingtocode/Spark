CREATE TABLE IF NOT EXISTS saved_lists (
    id UUID PRIMARY KEY,
    owner_id UUID,
    kind TEXT NOT NULL CHECK (kind IN ('creator', 'prospect')),
    dataset TEXT CHECK (dataset IN ('synthetic', 'real')),
    name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 120),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS saved_lists_owner_kind_name_idx
    ON saved_lists (
        COALESCE(owner_id, '00000000-0000-0000-0000-000000000000'::UUID),
        kind,
        lower(name)
    );

CREATE TABLE IF NOT EXISTS saved_list_entries (
    list_id UUID NOT NULL REFERENCES saved_lists(id) ON DELETE CASCADE,
    saved_match_id UUID NOT NULL REFERENCES saved_matches(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'shortlisted'
        CHECK (status IN ('shortlisted', 'contacted', 'replied', 'passed')),
    note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 2000),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (list_id, saved_match_id)
);

CREATE INDEX IF NOT EXISTS saved_list_entries_match_idx
    ON saved_list_entries (saved_match_id);
