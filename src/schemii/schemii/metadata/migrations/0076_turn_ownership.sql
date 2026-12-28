-- An attempt identifies one dispatch. A continuation keeps the logical turn
-- and acquires a fresh attempt. An automatic action inherits its caller's slot.
CREATE TABLE metadata.ai_attempts (
    attempt uuid PRIMARY KEY,
    product text NOT NULL,
    actor text NOT NULL,
    chat_id text NOT NULL,
    turn_id text NOT NULL,
    approval text,
    generation uuid UNIQUE,
    started boolean NOT NULL DEFAULT false
);
CREATE INDEX ai_attempts_product ON metadata.ai_attempts (product, attempt);
ALTER TABLE schemii.ai_turns ADD COLUMN attempt uuid;
ALTER TABLE schemii.ai_operations ADD COLUMN attempt uuid;
CREATE INDEX ai_active_operations ON schemii.ai_operations (attempt)
    WHERE status='running';
CREATE INDEX ai_active_attempts ON schemii.ai_turns (attempt)
    WHERE status IN ('queued','running');
