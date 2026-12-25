-- Keep the existing active-workspace constraint in force until the outcome
-- is durable. A lost owner cannot prove rollback once dispatch was possible.
ALTER TABLE schemii.console_transactions
    ADD COLUMN commit_pending boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT console_commit_pending_requires_open
        CHECK (NOT commit_pending OR status = 'open');
