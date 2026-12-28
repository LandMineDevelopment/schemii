-- Only private identities. No endpoint, credential, prompt or provider payload.
ALTER TABLE metadata.ai_attempts ADD COLUMN pi_stopped boolean NOT NULL DEFAULT false;
CREATE INDEX ai_attempt_stop ON metadata.ai_attempts (actor, turn_id);
CREATE TABLE metadata.pi_calls (
    id uuid PRIMARY KEY,
    operation text NOT NULL CHECK (operation IN ('login','models','refresh','turn')),
    actor text NOT NULL,
    deployment_id uuid NOT NULL,
    epoch bigint NOT NULL,
    app_route uuid NOT NULL,
    app_boot uuid NOT NULL,
    pi_route uuid NOT NULL,
    pi_boot uuid NOT NULL,
    parent uuid,
    turn_id text,
    credential_owner text,
    credential_id text,
    provider text,
    generation bigint,
    exchange uuid UNIQUE,
    deadline timestamptz NOT NULL,
    next_probe timestamptz NOT NULL,
    joined boolean NOT NULL DEFAULT false,
    stopping boolean NOT NULL DEFAULT false,
    CHECK ((parent IS NOT NULL) = (operation = 'turn')),
    CHECK ((parent IS NULL) = (turn_id IS NULL)),
    CHECK ((exchange IS NOT NULL) = (operation IN ('turn','refresh'))),
    CHECK ((generation IS NULL) = (operation = 'models'))
);
CREATE INDEX pi_parent ON metadata.pi_calls (parent) WHERE parent IS NOT NULL;
CREATE INDEX pi_actor_stop ON metadata.pi_calls (actor, turn_id) WHERE parent IS NOT NULL;
CREATE INDEX pi_login ON metadata.pi_calls (actor, deadline) WHERE operation='login' AND NOT joined;
CREATE INDEX pi_credential ON metadata.pi_calls (provider, credential_owner, generation);
CREATE INDEX pi_due ON metadata.pi_calls (next_probe);

-- Even an offline credential sweeper must retire every matching exchange.
CREATE FUNCTION metadata.stop_retired_pi_calls() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE actor_id text; key_id text;
BEGIN
    IF TG_TABLE_NAME = 'ai_credentials' THEN
        actor_id := OLD.owner_id;
        key_id := OLD.credential_id;
    END IF;
    UPDATE metadata.pi_calls SET stopping = true, next_probe = clock_timestamp()
      WHERE provider = OLD.provider_id AND credential_owner IS NOT DISTINCT FROM actor_id
        AND (actor_id IS NULL OR credential_id=key_id) AND generation <= OLD.generation AND NOT stopping;
    RETURN NULL;
END;
$$;
CREATE TRIGGER personal_pi_retirement AFTER UPDATE OF generation ON metadata.ai_credentials
    FOR EACH ROW WHEN (NEW.generation <> OLD.generation)
    EXECUTE FUNCTION metadata.stop_retired_pi_calls();
CREATE TRIGGER shared_pi_retirement AFTER UPDATE OF generation ON metadata.ai_instance_provider_credentials
    FOR EACH ROW WHEN (NEW.generation <> OLD.generation)
    EXECUTE FUNCTION metadata.stop_retired_pi_calls();

CREATE TRIGGER deleted_personal_pi AFTER DELETE ON metadata.ai_credentials
    FOR EACH ROW EXECUTE FUNCTION metadata.stop_retired_pi_calls();
CREATE TRIGGER deleted_shared_pi AFTER DELETE ON metadata.ai_instance_provider_credentials
    FOR EACH ROW EXECUTE FUNCTION metadata.stop_retired_pi_calls();
