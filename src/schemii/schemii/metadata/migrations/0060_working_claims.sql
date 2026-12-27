-- The uncertain receipt IS the exclusive claim. Outcome publication and
-- release are one UPDATE. No profile, workspace or lease owns this evidence.
ALTER TABLE schemii.working_outcomes
    ADD COLUMN nonce uuid UNIQUE,
    ADD COLUMN claimed_at timestamptz,
    ADD COLUMN operation text NOT NULL DEFAULT 'update_row',
    ADD COLUMN workspace_id text,
    ADD COLUMN review_digest text,
    ADD COLUMN store_id text,
    ADD COLUMN writable_id text,
    ADD COLUMN device numeric(20, 0),
    ADD COLUMN inode numeric(20, 0),
    ADD COLUMN birth text,
    ADD COLUMN started_digest text,
    ADD COLUMN intended_digest text;

-- 0053 deliberately kept receipts after profile deletion. Even a surviving
-- profile can identify only a logical resource. Never guess which inode was
-- opened. Keep all original rows, including duplicates for the same file.
UPDATE schemii.working_outcomes AS o SET writable_id = p.writable_id
FROM metadata.postgres_connections AS p
WHERE p.owner_id = 'user_schemii_connection_pool'
  AND p.id = o.profile_id AND p.backend = 'sqlite'
  AND p.writable_id IS NOT NULL;

-- NOT VALID preserves the legacy records while refusing new writes from
-- older binaries. A legacy uncertain row fences this entire metadata store.
ALTER TABLE schemii.working_outcomes
    ALTER COLUMN operation DROP DEFAULT,
    ALTER COLUMN claimed_at SET DEFAULT clock_timestamp(),
    ADD CONSTRAINT working_write_evidence CHECK ((
        nonce IS NOT NULL
        AND claimed_at IS NOT NULL
        AND store_id COLLATE "C" ~ '^[0-9a-f]{64}$'
        AND writable_id COLLATE "C" ~ '^writable_[0-9a-f]{32}$'
        AND device BETWEEN 1 AND 18446744073709551615
        AND inode BETWEEN 1 AND 18446744073709551615
        AND length(birth) BETWEEN 1 AND 63 AND birth <> '-'
        AND (
            (operation = 'update_row' AND workspace_id IS NULL AND review_digest IS NULL)
            OR (operation IN ('migration_apply', 'bulk_import')
                AND workspace_id COLLATE "C" ~ '^sw_[0-9a-f]{32}$'
                AND review_digest COLLATE "C" ~ '^[0-9a-f]{64}$')
        )
        AND (started_digest IS NULL OR started_digest COLLATE "C" ~ '^[0-9a-f]{64}$')
        AND (intended_digest IS NULL OR (started_digest IS NOT NULL
            AND intended_digest COLLATE "C" ~ '^[0-9a-f]{64}$'))
        AND (outcome <> 'committed' OR intended_digest IS NOT NULL)
    ) IS TRUE) NOT VALID;

-- A different manifest, alias or workspace cannot change either exclusion.
CREATE UNIQUE INDEX working_claim_resource ON schemii.working_outcomes (writable_id)
    WHERE outcome = 'uncertain' AND nonce IS NOT NULL;
CREATE UNIQUE INDEX working_claim_file ON schemii.working_outcomes (device, inode, birth)
    WHERE outcome = 'uncertain' AND nonce IS NOT NULL;
CREATE INDEX working_legacy_quarantine ON schemii.working_outcomes (operation_id)
    WHERE outcome = 'uncertain' AND nonce IS NULL;

-- Only append checkpoints and finalize a still-active claim. An administrative
-- disposition belongs in its own audit history, never on the original receipt.
CREATE FUNCTION schemii.guard_working_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' OR OLD.nonce IS NULL OR OLD.outcome <> 'uncertain'
        OR (to_jsonb(NEW) - ARRAY['started_digest','intended_digest','outcome'])
           IS DISTINCT FROM (to_jsonb(OLD) - ARRAY['started_digest','intended_digest','outcome'])
        OR (OLD.started_digest IS NOT NULL AND NEW.started_digest IS DISTINCT FROM OLD.started_digest)
        OR (OLD.intended_digest IS NOT NULL AND NEW.intended_digest IS DISTINCT FROM OLD.intended_digest)
        OR (NEW.intended_digest IS NOT NULL AND OLD.started_digest IS NULL)
        OR (NEW.outcome = 'committed' AND OLD.intended_digest IS NULL)
    THEN
        RAISE EXCEPTION 'Invalid working receipt transition' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER working_receipt_evidence
BEFORE UPDATE OR DELETE ON schemii.working_outcomes
FOR EACH ROW EXECUTE FUNCTION schemii.guard_working_receipt();
