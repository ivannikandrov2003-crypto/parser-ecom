ALTER TABLE longread_versions ADD COLUMN review jsonb;
-- Pin the current editorial baseline, even if an earlier draft was rejected.
ALTER TABLE longreads ADD COLUMN baseline_id bigint;
UPDATE longreads l SET baseline_id=(
    SELECT v.id FROM longread_versions v WHERE v.news_id=l.news_id
      AND v.status IN ('draft','published') ORDER BY (v.status='draft') DESC LIMIT 1
);
