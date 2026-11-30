-- Entrypoint overrides of the endpoint's preset (S-128): the whitelisted session fields a new
-- session of this endpoint takes over its preset, and who last wrote them (an agent through the
-- admin listener, or a user through the UI listener), which decides the orchestrator's ceilings.
ALTER TABLE endpoints ADD COLUMN IF NOT EXISTS overrides jsonb;
ALTER TABLE endpoints ADD COLUMN IF NOT EXISTS overrides_by text
    CHECK (overrides_by IN ('user', 'agent'));
ALTER TABLE endpoints DROP CONSTRAINT IF EXISTS endpoints_overrides_by_ck;
ALTER TABLE endpoints ADD CONSTRAINT endpoints_overrides_by_ck
    CHECK ((overrides IS NULL) = (overrides_by IS NULL));
