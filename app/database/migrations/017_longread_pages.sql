-- A single work item per story. Neither edits nor generation touch delivery state.
CREATE TABLE longreads (
    news_id bigint PRIMARY KEY REFERENCES news(id) ON DELETE CASCADE,
    state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','running','done','failed')),
    attempts integer NOT NULL DEFAULT 0,
    retry_at timestamptz NOT NULL DEFAULT now(),
    claim_token uuid,
    last_error text,
    revision bigint NOT NULL DEFAULT 0,
    tokens_used integer NOT NULL DEFAULT 0,
    started_at timestamptz
);
CREATE INDEX longread_pending ON longreads(retry_at) WHERE state IN ('queued','running');

CREATE TABLE longread_quota (day date PRIMARY KEY, runs integer NOT NULL);

CREATE TABLE longread_versions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    news_id bigint NOT NULL REFERENCES longreads(news_id) ON DELETE CASCADE,
    news_edit_version bigint NOT NULL,
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','published','archived')),
    ecom_title text NOT NULL,
    body text NOT NULL,
    sources jsonb NOT NULL CHECK (jsonb_typeof(sources)='array'),
    model_used text NOT NULL,
    prompt_version text NOT NULL,
    input_tokens integer NOT NULL DEFAULT 0,
    output_tokens integer NOT NULL DEFAULT 0,
    generated_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
CREATE UNIQUE INDEX longread_active ON longread_versions(news_id,status) WHERE status <> 'archived';
CREATE INDEX longread_history ON longread_versions(news_id,id DESC);
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='news_web') THEN
        GRANT SELECT, INSERT, UPDATE ON longreads, longread_versions TO news_web, news_ai;
        GRANT SELECT, INSERT, UPDATE, DELETE ON longread_quota TO news_ai;
        GRANT USAGE ON SEQUENCE longread_versions_id_seq TO news_web, news_ai;
    END IF;
END $$;
