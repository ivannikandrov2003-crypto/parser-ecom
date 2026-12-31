-- Keep the latest revision even when an edit races with an Elasticsearch bulk request.
CREATE TABLE feed_search_queue (
    news_id bigint PRIMARY KEY,
    revision bigint NOT NULL DEFAULT 1
);

CREATE FUNCTION queue_feed_change() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    target bigint;
BEGIN
    IF TG_TABLE_NAME = 'raw_news' THEN
        SELECT id INTO target FROM public.news WHERE raw_news_id = NEW.id;
    ELSIF TG_OP = 'DELETE' THEN
        target := OLD.id;
    ELSE
        target := NEW.id;
    END IF;
    IF target IS NOT NULL THEN
        INSERT INTO public.feed_search_queue (news_id) VALUES (target)
        ON CONFLICT (news_id) DO UPDATE SET revision = feed_search_queue.revision + 1;
    END IF;
    RETURN NULL;
END $$;

CREATE TRIGGER feed_change AFTER INSERT OR DELETE OR UPDATE OF text, editor_title, full_text ON news
FOR EACH ROW EXECUTE FUNCTION queue_feed_change();
CREATE TRIGGER feed_source_change AFTER UPDATE OF checked, header, source_name, source, published_at, keywords ON raw_news
FOR EACH ROW EXECUTE FUNCTION queue_feed_change();

INSERT INTO feed_search_queue (news_id) SELECT id FROM news;
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'news_web') THEN
        GRANT SELECT ON feed_search_queue TO news_web;
        GRANT SELECT (keywords) ON raw_news TO news_web;
        GRANT SELECT, INSERT, DELETE ON feed_search_queue TO news_ai;
    END IF;
END $$;
