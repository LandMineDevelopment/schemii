-- Keep these objects outside the domains granted wholesale to application roles.
-- Provisioning is offline. Bind a dedicated login to exactly one installation and
-- direction, grant USAGE, pin_session and only its corresponding entry point.
-- No role, installation or capability is activated by this migration.
CREATE SCHEMA owner_handoff;
REVOKE ALL ON SCHEMA owner_handoff FROM PUBLIC;

CREATE TABLE owner_handoff.principals (
    login regrole PRIMARY KEY,
    installation text NOT NULL CHECK (installation COLLATE "C" ~ '^[a-f0-9]{64}$'),
    purpose text NOT NULL CHECK (purpose IN ('issue', 'redeem')),
    UNIQUE (installation, purpose)
);

CREATE TABLE owner_handoff.permits (
    token_digest bytea PRIMARY KEY CHECK (octet_length(token_digest) = 32),
    installation text NOT NULL CHECK (installation COLLATE "C" ~ '^[a-f0-9]{64}$'),
    epoch text NOT NULL CHECK (epoch COLLATE "C" ~ '^[a-f0-9]{64}$'),
    seq bigint NOT NULL CHECK (seq BETWEEN 1 AND 9007199254740991),
    binding bytea NOT NULL CHECK (octet_length(binding) = 32),
    authority bytea NOT NULL CHECK (octet_length(authority) = 32),
    session_ref text CHECK (session_ref COLLATE "C" ~ '^[a-f0-9]{64}$'),
    expires_at timestamptz NOT NULL,
    UNIQUE (installation, epoch, seq)
);
CREATE INDEX owner_handoff_expiry ON owner_handoff.permits (installation, expires_at);
REVOKE ALL ON ALL TABLES IN SCHEMA owner_handoff FROM PUBLIC;

-- Use the authenticated login, even inside a definer function or after SET ROLE.
-- Pin just the matching account and session without granting a login access to
-- session inventories, password hashes or UPDATE rights for SELECT FOR SHARE.
CREATE FUNCTION owner_handoff.pin_session(site text, reference text)
RETURNS TABLE(actor text, expires_at timestamptz)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT s.user_id, to_timestamp(s.expires_at)
    FROM metadata.auth_sessions s
    JOIN metadata.auth_accounts a ON a.user_id = s.user_id
    JOIN owner_handoff.principals p ON p.installation = site
    WHERE p.login = quote_ident(session_user)::regrole
      AND s.token_hash = reference AND NOT a.disabled
      AND s.expires_at > extract(epoch FROM clock_timestamp())
    FOR SHARE OF p, s, a NOWAIT
$$;

CREATE FUNCTION owner_handoff.issue(
    site text, channel text, sequence_no bigint, token_hash bytea,
    operation_hash bytea, scope_hash bytea, reference text, ttl_ms integer
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF reference IS NULL OR ttl_ms IS NULL OR ttl_ms <= 0 OR NOT EXISTS (
        SELECT FROM owner_handoff.principals
        WHERE login = quote_ident(session_user)::regrole
          AND installation = site AND purpose = 'issue' FOR SHARE NOWAIT
    ) THEN
        RETURN false;
    END IF;

    DELETE FROM owner_handoff.permits WHERE token_digest IN (
        SELECT token_digest FROM owner_handoff.permits
        WHERE installation = site AND expires_at <= statement_timestamp()
        ORDER BY expires_at LIMIT 16 FOR UPDATE SKIP LOCKED
    );
    INSERT INTO owner_handoff.permits
        (installation, epoch, seq, token_digest, binding, authority, session_ref, expires_at)
    VALUES (site, channel, sequence_no, token_hash, operation_hash, scope_hash, reference,
            statement_timestamp() + least(ttl_ms, 15000) * interval '1 millisecond')
    ON CONFLICT DO NOTHING;
    RETURN FOUND;
END;
$$;

-- Keep a short-lived sequence tombstone, erase the session reference in the
-- winning update and release it only to that transaction. Never wait for a peer.
CREATE FUNCTION owner_handoff.redeem(site text, token_hash bytea, operation_hash bytea)
RETURNS TABLE(session_ref text, authority bytea, expires_at timestamptz)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH candidate AS (
        SELECT h.token_digest, h.session_ref
        FROM owner_handoff.permits h
        JOIN owner_handoff.principals p USING (installation)
        WHERE p.login = quote_ident(session_user)::regrole AND p.purpose = 'redeem'
          AND h.installation = site AND h.token_digest = token_hash
          AND h.binding = operation_hash AND h.session_ref IS NOT NULL
          AND h.expires_at > clock_timestamp()
        FOR UPDATE OF h SKIP LOCKED FOR SHARE OF p NOWAIT
    )
    UPDATE owner_handoff.permits h SET session_ref = NULL
    FROM candidate c WHERE h.token_digest = c.token_digest AND h.expires_at > clock_timestamp()
    RETURNING c.session_ref, h.authority, h.expires_at
$$;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA owner_handoff FROM PUBLIC;
