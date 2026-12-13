-- All deployed profiles are PostgreSQL. Keep their IDs, revision counters,
-- network constraints and credential foreign keys intact. The common-only
-- package still ends at 0001, as it did for the ownership change in 0042.
ALTER TABLE metadata.postgres_connections
    ADD COLUMN backend text NOT NULL DEFAULT 'postgresql',
    ADD COLUMN profile_version smallint NOT NULL DEFAULT 1,
    ADD CONSTRAINT postgres_connections_supported_profile
        CHECK (backend = 'postgresql' AND profile_version = 1);

-- Expanding the supported profiles later must not allow a saved reference
-- (including its authenticated password context) to change engines in place.
CREATE FUNCTION metadata.prevent_connection_backend_change()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.backend IS DISTINCT FROM OLD.backend THEN
        RAISE EXCEPTION 'A saved connection cannot change backend'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER connection_backend_immutable
BEFORE UPDATE OF backend ON metadata.postgres_connections
FOR EACH ROW EXECUTE FUNCTION metadata.prevent_connection_backend_change();
