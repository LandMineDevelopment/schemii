-- New operations keep native identifiers in their provider lease. Historical
-- receipts remain readable without manufacturing a PID for a new transaction.
ALTER TABLE schemii.console_transactions ALTER COLUMN backend_pid DROP NOT NULL;
