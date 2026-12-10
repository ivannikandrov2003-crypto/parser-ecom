CREATE TABLE editor_accounts (
    username text PRIMARY KEY CHECK (username ~ '^[a-z0-9_.-]{3,40}$'),
    display_name text NOT NULL CHECK (char_length(display_name) <= 80),
    password_salt bytea NOT NULL CHECK (octet_length(password_salt) = 16),
    password_hash bytea NOT NULL CHECK (octet_length(password_hash) = 32),
    created_at timestamptz NOT NULL DEFAULT now()
);

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'news_web') THEN
        GRANT SELECT, INSERT ON editor_accounts TO news_web;
    END IF;
END $$;
