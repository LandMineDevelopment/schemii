-- One current refresh attempt per physical storage identity, independent of
-- the acting user. Losing a dispatched attempt never licenses another refresh.
ALTER TABLE metadata.ai_credentials
    ADD COLUMN refresh_attempt uuid,
    ADD COLUMN refresh_until timestamptz,
    ADD COLUMN refresh_pending boolean NOT NULL DEFAULT false,
    ADD CHECK ((refresh_attempt IS NULL) = (refresh_until IS NULL)
        AND (NOT refresh_pending OR refresh_attempt IS NOT NULL)
        AND (refresh_attempt IS NULL OR (provider_id = 'openai-codex' AND ciphertext IS NOT NULL)));

ALTER TABLE metadata.ai_instance_provider_credentials
    ADD COLUMN refresh_attempt uuid,
    ADD COLUMN refresh_until timestamptz,
    ADD COLUMN refresh_pending boolean NOT NULL DEFAULT false,
    ADD CHECK ((refresh_attempt IS NULL) = (refresh_until IS NULL)
        AND (NOT refresh_pending OR refresh_attempt IS NOT NULL)
        AND (refresh_attempt IS NULL OR (provider_id = 'openai-codex' AND ciphertext IS NOT NULL)));

-- Logout, inactivity, first-login reservation, cancellation and replacement
-- all fence by advancing generation. Login may retain a known-good envelope
-- but can never promote an unconfirmed predecessor into a new generation.
CREATE FUNCTION metadata.retire_credential_lease() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.refresh_pending AND NEW.ciphertext IS NOT DISTINCT FROM OLD.ciphertext THEN
        NEW.ciphertext := NULL;
        NEW.nonce := NULL;
        NEW.key_version := NULL;
    END IF;
    NEW.refresh_attempt := NULL;
    NEW.refresh_until := NULL;
    NEW.refresh_pending := false;
    RETURN NEW;
END;
$$;

CREATE TRIGGER retire_login_refresh BEFORE UPDATE OF generation ON metadata.ai_credentials
    FOR EACH ROW WHEN (NEW.generation <> OLD.generation)
    EXECUTE FUNCTION metadata.retire_credential_lease();
CREATE TRIGGER retire_instance_refresh BEFORE UPDATE OF generation ON metadata.ai_instance_provider_credentials
    FOR EACH ROW WHEN (NEW.generation <> OLD.generation)
    EXECUTE FUNCTION metadata.retire_credential_lease();
