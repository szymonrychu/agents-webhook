-- Endpoint type "raw" (S-318): any JSON object body, exposed whole to the prompt template.
ALTER TABLE endpoints DROP CONSTRAINT IF EXISTS endpoints_type_check;
ALTER TABLE endpoints ADD CONSTRAINT endpoints_type_check CHECK (type IN
    ('grafana-alert', 'gitlab-issue', 'gitlab-mr', 'github-issue', 'github-pr', 'raw'));
ALTER TABLE events DROP CONSTRAINT IF EXISTS events_source_check;
ALTER TABLE events ADD CONSTRAINT events_source_check
    CHECK (source IN ('github', 'gitlab', 'grafana', 'raw'));
ALTER TABLE events DROP CONSTRAINT IF EXISTS events_kind_check;
ALTER TABLE events ADD CONSTRAINT events_kind_check
    CHECK (kind IN ('mr', 'issue', 'comment', 'alert', 'raw'));
