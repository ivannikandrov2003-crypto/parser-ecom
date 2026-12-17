ALTER TABLE news ADD COLUMN telegram_vpn_pending boolean NOT NULL DEFAULT false;
COMMENT ON COLUMN news.telegram_vpn_pending IS
    'Попала в очередь до истечения 24 часов. Сохраняется при ожидании VPN до начала отправки.';

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'news_ai') THEN
        GRANT UPDATE (telegram_vpn_pending) ON news TO news_ai;
    END IF;
END $$;
