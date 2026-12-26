CREATE TABLE news_reactions (
    news_id bigint NOT NULL REFERENCES news(id) ON DELETE CASCADE,
    vote_key uuid NOT NULL,
    reaction text NOT NULL CHECK (reaction IN ('like', 'dislike')),
    PRIMARY KEY (news_id, vote_key)
);

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'news_web') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON news_reactions TO news_web;
    END IF;
END $$;
