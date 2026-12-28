-- Stable operator authority and the complete locked store are independent of
-- the serving process. A missed heartbeat never changes this assignment.
CREATE TABLE metadata.store_custody (
    authority uuid PRIMARY KEY,
    deployment_id uuid NOT NULL,
    backend text NOT NULL,
    profile_version integer NOT NULL CHECK (profile_version > 0),
    store_id text UNIQUE NOT NULL CHECK (store_id ~ '^[a-f0-9]{64}$'),
    backup_id text UNIQUE CHECK (backup_id ~ '^[a-f0-9]{64}$'),
    generation bigint NOT NULL CHECK (generation > 0),
    epoch bigint NOT NULL,
    route_id uuid NOT NULL,
    incarnation uuid NOT NULL,
    state text NOT NULL CHECK (state IN ('serving','draining','detached')),
    operations text[] NOT NULL,
    traits text[] NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE metadata.store_resources (
    authority uuid NOT NULL REFERENCES metadata.store_custody,
    writable_id text PRIMARY KEY,
    public_label text NOT NULL CHECK (length(public_label) BETWEEN 1 AND 128),
    device numeric(20) NOT NULL,
    inode numeric(20) NOT NULL,
    birth text NOT NULL,
    UNIQUE (device, inode, birth)
);
CREATE INDEX store_resources_authority ON metadata.store_resources (authority);
CREATE TABLE metadata.store_releases (
    authority uuid NOT NULL REFERENCES metadata.store_custody,
    generation bigint NOT NULL,
    epoch bigint NOT NULL,
    route_id uuid NOT NULL,
    incarnation uuid NOT NULL,
    proof uuid NOT NULL UNIQUE,
    reason text NOT NULL CHECK (reason IN ('detached','fenced')),
    released_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (authority, generation)
);

-- Every original claim, index, disposition and legacy quarantine survives.
-- The existing receipt trigger also protects these columns from later edits.
ALTER TABLE schemii.working_outcomes
    ADD COLUMN storage_authority uuid REFERENCES metadata.store_custody,
    ADD COLUMN custody_generation bigint CHECK (custody_generation > 0),
    ADD CONSTRAINT custody_pair CHECK (
        (storage_authority IS NULL) = (custody_generation IS NULL)
    );

CREATE FUNCTION schemii.require_working_custody() RETURNS trigger LANGUAGE plpgsql AS $$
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
           AND (f.device,f.inode,f.birth)=(NEW.device,NEW.inode,NEW.birth)
           FOR SHARE;
    END IF;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Working store unavailable' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER working_custody BEFORE INSERT ON schemii.working_outcomes
    FOR EACH ROW EXECUTE FUNCTION schemii.require_working_custody();

-- No SQL, file path, credentials, session tokens or approval contents.
CREATE TABLE metadata.store_requests (
    operation uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    attempt uuid NOT NULL DEFAULT gen_random_uuid(),
    authority uuid NOT NULL REFERENCES metadata.store_custody,
    generation bigint NOT NULL,
    actor text NOT NULL,
    product text NOT NULL,
    profile_id text NOT NULL,
    role_id text NOT NULL,
    revision bigint NOT NULL,
    grant_revision bigint NOT NULL,
    actions text[] NOT NULL CHECK (cardinality(actions)>0),
    traits text[] NOT NULL,
    require_schema boolean NOT NULL,
    expires_at timestamptz NOT NULL DEFAULT clock_timestamp() + interval '60 seconds',
    dispatched_at timestamptz
);
CREATE INDEX store_requests_expiry ON metadata.store_requests (expires_at);
