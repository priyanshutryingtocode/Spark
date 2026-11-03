CREATE INDEX IF NOT EXISTS influencers_tags_gin_idx
    ON influencers USING GIN (tags);

CREATE INDEX IF NOT EXISTS prospects_tags_gin_idx
    ON prospects USING GIN (tags);

CREATE INDEX IF NOT EXISTS real_creator_accounts_tags_gin_idx
    ON real_creator_accounts USING GIN (tags);

CREATE INDEX IF NOT EXISTS real_companies_tags_gin_idx
    ON real_companies USING GIN (tags);
