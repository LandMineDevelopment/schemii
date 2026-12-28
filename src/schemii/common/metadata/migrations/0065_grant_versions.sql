-- These counters outlive the authority they describe. Deleting a grant and
-- restoring it later must never make a previously captured decision current.
CREATE TABLE metadata.grant_versions (
    actor_id text NOT NULL,
    scope text NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    PRIMARY KEY (actor_id, scope)
);

-- Scope '*' applies to the account, '' to private targets, a connection ID
-- to that managed source, and 'dashboard:<id>' to the shared report alone.
CREATE FUNCTION metadata.grant_revision(actor text, profile text, dashboard text DEFAULT NULL)
RETURNS bigint LANGUAGE sql STABLE AS $$
    SELECT coalesce(sum(revision), 0)::bigint
      FROM metadata.grant_versions
     WHERE actor_id = actor
       AND scope IN ('*', coalesce(profile, ''), 'dashboard:' || dashboard)
$$;
