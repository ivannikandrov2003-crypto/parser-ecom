ALTER TABLE news
    ADD COLUMN full_text text,
    ADD COLUMN full_style text,
    ADD COLUMN full_attempts integer NOT NULL DEFAULT 0,
    ADD COLUMN full_retry_at timestamptz NOT NULL DEFAULT now();

CREATE INDEX news_pending_full ON news (created_at DESC)
    WHERE full_text IS NULL AND full_attempts < 3;

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'news_web') THEN
        GRANT SELECT (full_text, full_style) ON news TO news_web;
        GRANT UPDATE (full_text, full_style, full_attempts, full_retry_at) ON news TO news_ai;
    END IF;
END $$;
