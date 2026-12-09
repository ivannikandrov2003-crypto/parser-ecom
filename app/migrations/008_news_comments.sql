CREATE TABLE news_comments (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    news_id bigint NOT NULL REFERENCES news(id) ON DELETE CASCADE,
    body text NOT NULL CHECK (char_length(body) BETWEEN 1 AND 2000),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX news_comments_news_id_id ON news_comments (news_id, id DESC);

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'news_web') THEN
        GRANT SELECT, INSERT ON news_comments TO news_web;
        GRANT USAGE ON SEQUENCE news_comments_id_seq TO news_web;
    END IF;
END $$;
