-- The migration login owns this record. Serving members may observe the
-- barrier but may never start, clear or acknowledge an upgrade for a peer.
ALTER TABLE metadata.deployment DROP CONSTRAINT deployment_phase_check,
    ADD CONSTRAINT deployment_phase_check CHECK (phase IN ('open','draining','upgrading'));
CREATE TABLE metadata.deployment_changes (
    request uuid PRIMARY KEY,
    deployment_id uuid NOT NULL,
    epoch bigint NOT NULL,
    destination text NOT NULL CHECK (destination IN ('single','cluster')),
    protocol integer NOT NULL,
    schema_digest text NOT NULL,
    policy_version text NOT NULL,
    key_version text NOT NULL,
    requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    stopped_proof uuid UNIQUE,
    outcome text CHECK (outcome IN ('withdrawn','applied')),
    CHECK (outcome IS NULL OR (outcome = 'applied') = (stopped_proof IS NOT NULL))
);
CREATE UNIQUE INDEX deployment_one_change ON metadata.deployment_changes(deployment_id)
    WHERE outcome IS NULL;

-- The route row can be reused by a replacement. Retain any predecessor that
-- failed to acknowledge retirement. Expiry alone never proves termination.
ALTER TABLE metadata.app_members ADD COLUMN drain_observed_at timestamptz;
CREATE TABLE metadata.unconfirmed_members (
    incarnation uuid PRIMARY KEY,
    epoch bigint NOT NULL,
    route_id uuid NOT NULL,
    proof uuid UNIQUE
);
CREATE INDEX unconfirmed_epoch ON metadata.unconfirmed_members(epoch) WHERE proof IS NULL;

CREATE FUNCTION metadata.record_lost_member() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF OLD.state <> 'retired' THEN
        INSERT INTO metadata.unconfirmed_members(incarnation,epoch,route_id)
        VALUES (OLD.incarnation,OLD.epoch,OLD.route_id);
    END IF;
    NEW.drain_observed_at := NULL;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION metadata.record_lost_member() FROM PUBLIC;
CREATE TRIGGER record_lost_member BEFORE UPDATE OF incarnation ON metadata.app_members
    FOR EACH ROW WHEN (OLD.incarnation <> NEW.incarnation)
    EXECUTE FUNCTION metadata.record_lost_member();
