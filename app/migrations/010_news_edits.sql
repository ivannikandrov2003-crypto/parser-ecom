ALTER TABLE news
    ADD COLUMN editor_title text,
    ADD COLUMN edit_version bigint NOT NULL DEFAULT 0;

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'news_web') THEN
        GRANT SELECT (editor_title, edit_version), UPDATE (editor_title, text, edit_version) ON news TO news_web;
    END IF;
END $$;
