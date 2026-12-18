ALTER TABLE news
    ADD COLUMN likes bigint NOT NULL DEFAULT 0 CHECK (likes >= 0),
    ADD COLUMN dislikes bigint NOT NULL DEFAULT 0 CHECK (dislikes >= 0);

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'news_web') THEN
        GRANT SELECT (likes, dislikes), UPDATE (likes, dislikes) ON news TO news_web;
    END IF;
END $$;
