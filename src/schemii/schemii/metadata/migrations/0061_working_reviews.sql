CREATE INDEX working_receipt_resource ON schemii.working_outcomes (writable_id);
CREATE INDEX working_receipt_file ON schemii.working_outcomes (device, inode, birth);

-- Exact canonical JSON includes the native plan digest, never the batch or
-- target contents. No relationship to mutable profiles or workspace lifetimes.
CREATE TABLE schemii.working_reviews (
    id uuid PRIMARY KEY,
    actor_id text NOT NULL,
    workspace_id text NOT NULL CHECK (workspace_id COLLATE "C" ~ '^sw_[0-9a-f]{32}$'),
    digest text NOT NULL UNIQUE,
    envelope json NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((
        octet_length(envelope::text) BETWEEN 1 AND 4096
        AND digest = encode(sha256(convert_to(envelope::text, 'UTF8')), 'hex')
        AND (envelope ->> 'version') = '1'
        AND (envelope ->> 'id') = id::text
        AND (envelope #>> '{binding,actor_id}') = actor_id
        AND (envelope ->> 'workspace_id') = workspace_id
        AND (
            (envelope ->> 'operation' = 'migration_apply' AND envelope ->> 'batch_digest' IS NULL)
            OR (envelope ->> 'operation' = 'bulk_import'
                AND (envelope ->> 'batch_digest') COLLATE "C" ~ '^[0-9a-f]{64}$')
        )
        AND (envelope ->> 'plan_digest') COLLATE "C" ~ '^[0-9a-f]{64}$'
    ) IS TRUE)
);

-- One review is consumed by exactly one invocation, even on rollback. The
-- separate approval records the last check before native COMMIT dispatch.
CREATE TABLE schemii.working_approvals (
    operation_id uuid PRIMARY KEY REFERENCES schemii.working_reviews(id)
        REFERENCES schemii.working_outcomes(operation_id),
    confirmed boolean NOT NULL,
    approved_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Isolation is an audit event. No disposition releases a claim or provides a
-- transaction result. The replacement must have its own reviewed baseline.
CREATE TABLE schemii.working_dispositions (
    operation_id uuid PRIMARY KEY REFERENCES schemii.working_outcomes(operation_id),
    replacement_review_id uuid NOT NULL UNIQUE REFERENCES schemii.working_reviews(id),
    actor_id text NOT NULL,
    evidence_digest text NOT NULL CHECK (evidence_digest COLLATE "C" ~ '^[0-9a-f]{64}$'),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE FUNCTION schemii.preserve_working_evidence() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Working evidence is immutable' USING ERRCODE = '23514';
END;
$$;

CREATE TRIGGER immutable_working_review BEFORE UPDATE OR DELETE ON schemii.working_reviews
FOR EACH ROW EXECUTE FUNCTION schemii.preserve_working_evidence();
CREATE TRIGGER immutable_working_approval BEFORE UPDATE OR DELETE ON schemii.working_approvals
FOR EACH ROW EXECUTE FUNCTION schemii.preserve_working_evidence();
CREATE TRIGGER immutable_working_disposition BEFORE UPDATE OR DELETE ON schemii.working_dispositions
FOR EACH ROW EXECUTE FUNCTION schemii.preserve_working_evidence();

-- A profile-level lock alone cannot serialize different aliases. Use the
-- same transaction lock for admission, lifecycle changes and recovery.
CREATE FUNCTION schemii.lock_working_target(resource text, dev numeric, ino numeric, born text)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('working:' || resource, 0));
    PERFORM pg_advisory_xact_lock(hashtextextended(
        'working-file:' || dev::text || ':' || ino::text || ':' || born, 0
    ));
END;
$$;

CREATE FUNCTION schemii.admit_working_claim() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM schemii.lock_working_target(NEW.writable_id, NEW.device, NEW.inode, NEW.birth);
    IF NEW.operation = 'update_row' THEN
        IF EXISTS (SELECT FROM schemii.working_reviews WHERE id = NEW.operation_id) THEN
            RAISE EXCEPTION 'Reserved review identity' USING ERRCODE = '23514';
        END IF;
    ELSE
        PERFORM 1 FROM schemii.working_reviews r
        JOIN schemii.snapshot_workspaces w ON w.id = r.workspace_id AND w.owner_id = r.actor_id
        WHERE r.id = NEW.operation_id AND r.actor_id = NEW.actor_id
          AND r.workspace_id = NEW.workspace_id AND r.digest = NEW.review_digest
          AND decode(r.digest, 'hex') = NEW.request_fingerprint
          AND r.envelope ->> 'operation' = NEW.operation
          AND r.envelope #>> '{file,store}' = NEW.store_id
          AND r.envelope #>> '{file,resource}' = NEW.writable_id
          AND r.envelope #>> '{file,device}' = NEW.device::text
          AND r.envelope #>> '{file,inode}' = NEW.inode::text
          AND r.envelope #>> '{file,birth}' = NEW.birth
          AND r.envelope #>> '{binding,identity,profile_id}' = NEW.profile_id
          AND r.envelope #>> '{binding,identity,revision}' = NEW.revision::text
          AND w.connection_id = NEW.profile_id AND w.connection_revision = NEW.revision
          AND w.writable_id = NEW.writable_id
          AND w.revision::text = r.envelope ->> 'revision'
          AND w.fingerprint = r.envelope ->> 'source_fingerprint'
          AND (w.desired_design ->> 'fingerprint') IS NOT DISTINCT FROM
              (r.envelope ->> 'design_fingerprint')
        FOR SHARE OF w;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Working review changed' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER working_review_required BEFORE INSERT ON schemii.working_outcomes
FOR EACH ROW EXECUTE FUNCTION schemii.admit_working_claim();

-- The API can explain the refusal before writing. Triggers enforce the
-- same decision under the same transaction lock, including on cascades.
CREATE FUNCTION schemii.working_resource_quarantined(resource text)
RETURNS boolean LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('working:' || resource, 0));
    RETURN EXISTS (
        SELECT FROM schemii.working_outcomes WHERE outcome = 'uncertain'
          AND (nonce IS NULL OR writable_id = resource)
    );
END;
$$;

CREATE FUNCTION schemii.protect_working_resource() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF schemii.working_resource_quarantined(OLD.writable_id) THEN
        RAISE EXCEPTION 'Working resource is quarantined' USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;
$$;

-- Row triggers also cover cascaded workspace deletion on owner removal.
CREATE TRIGGER protect_working_workspace BEFORE UPDATE OR DELETE ON schemii.snapshot_workspaces
FOR EACH ROW WHEN (OLD.writable_id IS NOT NULL)
EXECUTE FUNCTION schemii.protect_working_resource();
CREATE TRIGGER protect_working_profile BEFORE UPDATE OR DELETE ON metadata.postgres_connections
FOR EACH ROW WHEN (OLD.writable_id IS NOT NULL)
EXECUTE FUNCTION schemii.protect_working_resource();

CREATE FUNCTION schemii.check_working_disposition() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM schemii.working_dispositions WHERE operation_id = OLD.operation_id) THEN
        RAISE EXCEPTION 'Cannot change an isolated receipt' USING ERRCODE = '23514';
    END IF;
    IF NEW.outcome = 'committed' AND NEW.operation <> 'update_row'
       AND NOT EXISTS (
           SELECT FROM schemii.working_approvals WHERE operation_id = OLD.operation_id
             AND (OLD.operation <> 'migration_apply' OR confirmed)
       ) THEN
        RAISE EXCEPTION 'Missing working approval' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER working_disposition_fence BEFORE UPDATE ON schemii.working_outcomes
FOR EACH ROW EXECUTE FUNCTION schemii.check_working_disposition();
