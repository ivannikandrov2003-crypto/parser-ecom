ALTER TABLE news
    ADD COLUMN views bigint NOT NULL DEFAULT 0 CHECK (views >= 0),
    ADD COLUMN copies bigint NOT NULL DEFAULT 0 CHECK (copies >= 0),
    ADD COLUMN source_clicks bigint NOT NULL DEFAULT 0 CHECK (source_clicks >= 0);

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'news_web') THEN
        GRANT SELECT (views, copies, source_clicks), UPDATE (views, copies, source_clicks) ON news TO news_web;
    END IF;
END $$;
