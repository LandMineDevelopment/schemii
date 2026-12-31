-- The untagged Linux binding and its original review bytes stay as they were.
-- The Android alternative carries both marked objects. Never invent a birth.
CREATE FUNCTION schemii.working_uint64(digits text)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN digits COLLATE "C" ~ '^[1-9][0-9]{0,19}$'
        THEN digits::numeric <= 18446744073709551615 ELSE false END
$$;

-- Rebuilding from text also checks the exact keys and JSON scalar types:
-- e.g. the number 123 and the string "123" have the same ->> projection.
CREATE FUNCTION schemii.valid_android_object(obj jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT (
        obj = jsonb_build_object(
            'device', obj ->> 'device', 'inode', obj ->> 'inode',
            'generation', obj ->> 'generation', 'creationId', obj ->> 'creationId'
        )
        AND schemii.working_uint64(obj ->> 'device')
        AND schemii.working_uint64(obj ->> 'inode')
        AND (obj ->> 'generation') COLLATE "C" ~ '^[0-9a-f]{8}$'
        AND (obj ->> 'creationId') COLLATE "C" ~ '^[0-9a-f]{64}$'
    ) IS TRUE
$$;

CREATE FUNCTION schemii.valid_android_file(f jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT (
        f = jsonb_build_object(
            'version', 2, 'store', f ->> 'store', 'resource', f ->> 'resource',
            'directory', f -> 'directory', 'database', f -> 'database'
        )
        AND f ->> 'version' = '2'
        AND (f ->> 'store') COLLATE "C" ~ '^[0-9a-f]{64}$'
        AND (f ->> 'resource') COLLATE "C" ~ '^writable_[0-9a-f]{32}$'
        AND schemii.valid_android_object(f -> 'directory')
        AND schemii.valid_android_object(f -> 'database')
        AND f #>> '{directory,creationId}' <> f #>> '{database,creationId}'
        AND (f #>> '{directory,device}', f #>> '{directory,inode}')
            <> (f #>> '{database,device}', f #>> '{database,inode}')
    ) IS TRUE
$$;

CREATE FUNCTION schemii.valid_working_target(
    resource text, dev numeric, ino numeric, born text, android jsonb
) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT (
        resource COLLATE "C" ~ '^writable_[0-9a-f]{32}$'
        AND dev BETWEEN 1 AND 18446744073709551615
        AND ino BETWEEN 1 AND 18446744073709551615
        AND CASE WHEN android IS NULL THEN length(born) BETWEEN 1 AND 63 AND born <> '-'
            ELSE born IS NULL AND schemii.valid_android_file(android)
                AND android ->> 'resource' = resource
                AND android #>> '{database,device}' = dev::text
                AND android #>> '{database,inode}' = ino::text
        END
    ) IS TRUE
$$;

-- Keep the 0060 NOT VALID boundary for pre-nonce receipts. Its transition
-- trigger compares the entire row except checkpoints and outcome, including
-- both new columns. Old busy receipts may have held a real reservation, so
-- conservatively retain their evidence as well.
ALTER TABLE schemii.working_outcomes
    ADD COLUMN android_file jsonb,
    ADD COLUMN initial_busy boolean NOT NULL DEFAULT false,
    DROP CONSTRAINT working_write_evidence,
    ADD CONSTRAINT working_write_evidence CHECK ((
        nonce IS NOT NULL
        AND claimed_at IS NOT NULL
        AND (NOT initial_busy OR (outcome = 'busy'
            AND started_digest IS NULL AND intended_digest IS NULL))
        AND store_id COLLATE "C" ~ '^[0-9a-f]{64}$'
        AND schemii.valid_working_target(writable_id, device, inode, birth, android_file)
        AND (android_file IS NULL OR android_file ->> 'store' = store_id)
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

ALTER TABLE metadata.store_resources
    ADD COLUMN android_file jsonb,
    ALTER COLUMN birth DROP NOT NULL,
    ADD CONSTRAINT store_resource_evidence CHECK (
        schemii.valid_working_target(writable_id, device, inode, birth, android_file)
    );

-- Physical exclusion is independent of store, resource, directory and profile.
-- The four validated strings contain only ASCII digits and lowercase hex.
CREATE FUNCTION schemii.working_file_key(dev numeric, ino numeric, born text, android jsonb)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN android IS NULL THEN dev::text || ':' || ino::text || ':' || born
        ELSE encode(sha256(convert_to(
            '[2,"' || (android #>> '{database,device}') ||
            '","' || (android #>> '{database,inode}') ||
            '","' || (android #>> '{database,generation}') ||
            '","' || (android #>> '{database,creationId}') || '"]', 'UTF8'
        )), 'hex')
    END
$$;

-- Preserve both Linux unique indexes and the independent writable-ID fences.
CREATE UNIQUE INDEX working_claim_android_file ON schemii.working_outcomes
    (schemii.working_file_key(device, inode, birth, android_file))
    WHERE outcome = 'uncertain' AND nonce IS NOT NULL AND android_file IS NOT NULL;
CREATE UNIQUE INDEX store_resource_android_file ON metadata.store_resources
    (schemii.working_file_key(device, inode, birth, android_file))
    WHERE android_file IS NOT NULL;
CREATE INDEX working_receipt_physical ON schemii.working_outcomes
    (schemii.working_file_key(device, inode, birth, android_file));

-- The four-argument 0061 entry point and its lock namespace remain in force.
CREATE FUNCTION schemii.lock_working_target(
    resource text, dev numeric, ino numeric, born text, android jsonb
) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('working:' || resource, 0));
    PERFORM pg_advisory_xact_lock(hashtextextended(
        'working-file:' || schemii.working_file_key(dev, ino, born, android), 0
    ));
END;
$$;

-- Preserve the json column and digest over its original bytes. Detect duplicate
-- keys before jsonb conversion, and check integer tokens in the original json.
CREATE FUNCTION schemii.valid_working_review_file(doc json)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT (
        doc::text IS JSON OBJECT WITH UNIQUE KEYS
        AND (doc -> 'version')::text = '1'
        AND CASE WHEN doc #> '{file,version}' IS NOT NULL THEN
            (doc #> '{file,version}')::text = '2'
            AND schemii.valid_android_file((doc -> 'file')::jsonb)
        ELSE
            (doc -> 'file')::jsonb = jsonb_build_object(
                'store', doc #>> '{file,store}', 'resource', doc #>> '{file,resource}',
                'device', doc #> '{file,device}', 'inode', doc #> '{file,inode}',
                'birth', doc #>> '{file,birth}'
            )
            AND (doc #>> '{file,store}') COLLATE "C" ~ '^[0-9a-f]{64}$'
            AND (doc #>> '{file,resource}') COLLATE "C" ~ '^writable_[0-9a-f]{32}$'
            AND schemii.working_uint64((doc #> '{file,device}')::text)
            AND schemii.working_uint64((doc #> '{file,inode}')::text)
            AND length(doc #>> '{file,birth}') BETWEEN 1 AND 63
            AND doc #>> '{file,birth}' <> '-'
        END
    ) IS TRUE
$$;

ALTER TABLE schemii.working_reviews
    ADD CONSTRAINT working_review_file CHECK (
        schemii.valid_working_review_file(envelope)
    ) NOT VALID;
CREATE INDEX working_review_resource ON schemii.working_reviews
    ((envelope #>> '{file,resource}'));

CREATE FUNCTION schemii.working_file_binding(
    store text, resource text, dev numeric, ino numeric, born text, android jsonb
) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
    SELECT coalesce(android, jsonb_build_object(
        'store', store, 'resource', resource, 'device', dev, 'inode', ino, 'birth', born
    ))
$$;

-- Check the entire reviewed file, including both Android objects. Recheck
-- shape at consumption as pre-upgrade reviews retain their original bytes.
CREATE OR REPLACE FUNCTION schemii.admit_working_claim() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- Only a direct refusal skips binding. A reserved writer that later
    -- reports SQLITE_BUSY must still pin its original identity.
    NEW.initial_busy := NEW.outcome = 'busy';
    PERFORM schemii.lock_working_target(
        NEW.writable_id, NEW.device, NEW.inode, NEW.birth, NEW.android_file
    );
    IF EXISTS (
        SELECT FROM schemii.working_outcomes WHERE outcome = 'uncertain' AND nonce IS NULL
    ) THEN
        RAISE EXCEPTION 'Legacy working claim is quarantined' USING ERRCODE = '23514';
    END IF;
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
          AND schemii.valid_working_review_file(r.envelope)
          AND (r.envelope -> 'file')::jsonb = schemii.working_file_binding(
              NEW.store_id, NEW.writable_id, NEW.device, NEW.inode, NEW.birth, NEW.android_file
          )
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

CREATE OR REPLACE FUNCTION schemii.require_working_custody() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.storage_authority IS NULL THEN
        PERFORM 1 FROM metadata.deployment WHERE profile='single' AND phase='open' FOR SHARE;
    ELSE
        PERFORM 1 FROM metadata.store_custody c
          JOIN metadata.store_resources f USING (authority)
          JOIN metadata.deployment d ON d.deployment_id=c.deployment_id AND d.epoch=c.epoch
          JOIN metadata.app_members m ON m.route_id=c.route_id AND m.epoch=c.epoch
            AND m.incarnation=c.incarnation
         WHERE c.authority=NEW.storage_authority AND c.generation=NEW.custody_generation
           AND d.profile='cluster' AND d.phase='open' AND c.state='serving'
           AND m.state='ready' AND m.expires_at>clock_timestamp()
           AND c.store_id=NEW.store_id AND f.writable_id=NEW.writable_id
           AND (f.device,f.inode,f.birth,f.android_file) IS NOT DISTINCT FROM
               (NEW.device,NEW.inode,NEW.birth,NEW.android_file)
           FOR SHARE;
    END IF;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Working store unavailable' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;

-- A reattachment can update the label and the custody generation, never the
-- store or its file evidence. A replacement needs a fresh writable ID.
CREATE TRIGGER immutable_store_identity BEFORE UPDATE ON metadata.store_custody
    FOR EACH ROW WHEN (OLD.store_id IS DISTINCT FROM NEW.store_id)
    EXECUTE FUNCTION schemii.preserve_working_evidence();
CREATE TRIGGER immutable_store_resource BEFORE UPDATE ON metadata.store_resources
    FOR EACH ROW WHEN (
        (OLD.authority, OLD.writable_id, OLD.device, OLD.inode, OLD.birth, OLD.android_file)
        IS DISTINCT FROM
        (NEW.authority, NEW.writable_id, NEW.device, NEW.inode, NEW.birth, NEW.android_file)
    ) EXECUTE FUNCTION schemii.preserve_working_evidence();
CREATE TRIGGER retain_store_resource BEFORE DELETE ON metadata.store_resources
    FOR EACH ROW EXECUTE FUNCTION schemii.preserve_working_evidence();

-- Serialize the first binding with reviews, store registration and claims.
-- Check receipts AFTER INSERT: a losing ON CONFLICT DO NOTHING must still
-- reach the busy fallback. A refusal neither admits a writer nor rebinds it.
CREATE FUNCTION schemii.check_working_binding() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    binding jsonb;
    store text;
    resource text;
BEGIN
    IF TG_TABLE_NAME = 'working_reviews' THEN
        binding := (NEW.envelope -> 'file')::jsonb;
    ELSE
        IF TG_TABLE_NAME = 'store_resources' THEN
            SELECT c.store_id INTO STRICT store FROM metadata.store_custody c
            WHERE c.authority = NEW.authority FOR UPDATE;
            IF (NEW.android_file IS NOT NULL AND NEW.android_file ->> 'store' <> store)
               OR EXISTS (
                   SELECT FROM metadata.store_resources f WHERE f.authority = NEW.authority
                     AND (f.android_file IS NULL) <> (NEW.android_file IS NULL)
               ) THEN
                RAISE EXCEPTION 'Working inventory changed' USING ERRCODE = '23514';
            END IF;
        ELSE
            store := NEW.store_id;
        END IF;
        binding := schemii.working_file_binding(
            store, NEW.writable_id, NEW.device, NEW.inode, NEW.birth, NEW.android_file
        );
    END IF;
    resource := binding ->> 'resource';
    IF TG_TABLE_NAME <> 'working_outcomes' THEN
        -- Claim admission already took this lock before attempting the insert.
        PERFORM pg_advisory_xact_lock(hashtextextended('working:' || resource, 0));
    END IF;
    IF EXISTS (
        SELECT FROM schemii.working_outcomes o
        WHERE o.writable_id = resource AND NOT o.initial_busy
          AND CASE WHEN o.nonce IS NULL THEN binding ? 'version'
              ELSE schemii.working_file_binding(
                  o.store_id, o.writable_id, o.device, o.inode, o.birth, o.android_file
              ) IS DISTINCT FROM binding
          END
    ) OR EXISTS (
        SELECT FROM schemii.working_reviews r
        WHERE r.envelope #>> '{file,resource}' = resource
          AND (r.envelope -> 'file')::jsonb IS DISTINCT FROM binding
    ) OR EXISTS (
        SELECT FROM metadata.store_resources f JOIN metadata.store_custody c USING (authority)
        WHERE f.writable_id = resource
          AND schemii.working_file_binding(
              c.store_id, f.writable_id, f.device, f.inode, f.birth, f.android_file
          ) IS DISTINCT FROM binding
    ) THEN
        RAISE EXCEPTION 'Working file binding changed' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER working_claim_binding AFTER INSERT ON schemii.working_outcomes
    FOR EACH ROW WHEN (NOT NEW.initial_busy) EXECUTE FUNCTION schemii.check_working_binding();
CREATE TRIGGER working_review_binding AFTER INSERT ON schemii.working_reviews
    FOR EACH ROW EXECUTE FUNCTION schemii.check_working_binding();
CREATE TRIGGER store_resource_binding AFTER INSERT ON metadata.store_resources
    FOR EACH ROW EXECUTE FUNCTION schemii.check_working_binding();
