# Operate SQLite working storage

Use this opt-in storage when you need a private working copy that can retain
changes across restarts. The application image checks the mount and its ability
to roll back a transaction. Provisioning creates no profile or grant.
[Register a profile and share it](#browse-and-edit-records) to let someone
browse the copy or correct a record. From a file diagram, you can also
[review and apply](#review-and-apply-a-change) limited table rebuilds and
typed imports.
[Managed snapshots](sqlite-snapshots.md) remain read-only.

With **Analytics** and the corresponding app permissions, authors can build
Schemoo models and Schemer dashboards on a working copy. AI tools in those
apps require separate authorization and are limited to permitted discovery
and analysis.

## Prepare a copy

Use the [Linux launcher prerequisites](../README.md#installation), GNU
`stat` with file birth times, Python 3.10+ with SQLite 3.31+, and persistent
local ext4, Btrfs or XFS storage with reliable locking and directory sync.
Use the same operator account with a trusted primary group. Its UID must differ
from the service UID (10001). Leave enough space
for the seed, the working database, its rollback journal and independent
backups. Avoid network filesystems.

Take a consistent SQLite backup, or copy a closed database when **all**
writers are stopped. Prepare the exported copy in rollback-journal mode
and close it cleanly. If it still has a journal, WAL or shared memory file,
have its owner recover it with SQLite before exporting again. Never remove
sidecars by hand. Use an absolute path to a private regular file no larger
than 64 MiB outside the primary checkout's `.schemii` directory. Avoid
symlinks and hard links. Provisioning verifies a staged copy and leaves
the original untouched.

## Before upgrading

Stop new writes and let active saves finish. Use the **old** release to
disable the writable mount before upgrading. Run `./start.sh` without
`--sqlite-writable`, adding `--name NAME` for a named instance. Keep every
older writer offline. Verify independent backups of the [working files](#back-up-retire-and-restore)
and metadata. The [metadata backup guide](recovery.md) covers the canonical
installation.

Migration 0060 timestamps new claims. Older receipts from 0053 still lack
a start time and physical file identity. **Any uncertain legacy receipt
blocks writes to every working copy sharing that metadata database**, even
after deletion of its original profile. A new profile or resource in the
same installation cannot clear this quarantine.

Migration 0062 preserves schema review access and clears previously
inactive import grants. Rebuilds require a new permission that starts off.
After upgrading, check each role and direct grant before enabling writes.

## Add and start

Keep the writable mount disabled during inventory changes. For an existing
canonical installation, running `./start.sh` without the writable flag
disables it. Then run

```bash
./start.sh --writable-add /absolute/private/export.sqlite3 'Warehouse'
./start.sh --writable-list
./start.sh --sqlite-writable
```

Choose a unique, printable label of 1–128 characters without leading or
trailing whitespace, path separators or colons. The inventory compares
normalized labels without regard to case. It holds up to 128 databases and
64 KiB of manifest data. Record the opaque ID printed by the add command.
The list includes that ID, creation time in UTC, mode and label.

For a [named instance](../README.md#isolated-local-instances), register the
instance first. Use the same name for every command, including after a port
change. Management commands do not take a port.

```bash
./start.sh --name research --port auto
./start.sh --name research --writable-add /absolute/private/export.sqlite3 'Warehouse'
./start.sh --name research --writable-list
./start.sh --name research --sqlite-writable
```

Repeat the flag on each start that needs the mount. When both inventories
have been provisioned, `./start.sh --sqlite-snapshots --sqlite-writable`
enables both independently. The snapshot mount stays read-only. Omit both
flags for a PostgreSQL-only start.

## Browse and edit records

1. In **Administration → Databases → SQLite working copies**, select an
   approved copy, register it and test the connection. Profiles have separate
   permissions. Profiles for the same copy share all changes.
2. Give a user or role Schemii access and permission to browse the whole
   copy. To allow corrections, check **Edit existing rows** in that same
   grant. Clearing this option leaves browsing enabled. Review other roles
   and direct grants when revoking access. Removing an unused profile leaves
   the file intact.
3. In **Workspaces → Working copies**, choose **Browse** and select a table.
   Use **Previous** and **Next** to page through ordered rows. **Preview only**
   means there is no proven stable ordering. Refresh to see recent changes.
4. Choose **Edit** to read the full record. Review the changed fields and
   choose **Save** or **Cancel**. You can change non-key text and integer
   values, including clearing nullable fields to NULL. Empty text and NULL
   are distinct. If another writer changed the row, reload it and review
   those changes before editing again.

Editing requires an ordinary table with an INTEGER PRIMARY KEY that aliases
SQLite’s rowid. A record larger than 65,536 bytes, including complete BLOBs,
is read-only. Tables with triggers or possible secondary writes are also
read-only in the row editor. There is no raw SQL write session or PostgreSQL
`COPY` path for working copies.

If a save is interrupted, reopen **Working copies** in the same browser
with the same account and select **Check outcome**. The browser remembers
the operation ID and row location, without saving your draft. Schemii checks
your current access before showing the result and reading the row again.
A failed refresh does not undo a committed save.

## Review and apply a change

Use a signed-in session with Schemii access and **App tools** on the
working profile. Keep the required permissions together in one role or
direct grant. Row editing grants none of these additional permissions.

- **Review schema** (`allow_schema_changes`) permits planning a rebuild.
  Applying it and checking its outcome also require **Apply schema**
  (`allow_schema_apply`) on the same role.
- **Import data** (`allow_import`) covers import review, execution and
  status independently of schema permissions.

In **Workspaces → New workspace**, choose the connection marked **SQLite**
and **Working copy** to inspect its current schema. To reopen an earlier
diagram, choose **File diagrams → Saved diagrams** and select **Open**.
Each rebuild or batch needs its own review and durable PostgreSQL receipt.
Enable browser storage so Schemii can retain the operation ID if the request
is interrupted.

Both operations check the whole database. Limits include a 4 MiB input
file, 1,000 rows across all tables, 63 declared columns per table, 64 KiB
per row including rowid and 1 MiB for row values and memory overhead.
Time and work limits can stop smaller operations. Views, triggers, virtual tables,
generated columns and tables without accessible rowids prevent verification.

### Prepare a table rebuild

The [saved design](sqlite-snapshots.md#edit-and-export-a-personal-design)
may change one independent table with an `INTEGER PRIMARY KEY` and plain `INTEGER`,
`REAL`, `TEXT` or `BLOB` columns. Append nullable columns or add `NOT NULL`
to non-key columns containing no nulls. Keep the key, column order, types
and `STRICT` setting. Indexes, defaults, `AUTOINCREMENT`, checks and foreign
keys on the table block the rebuild. Any incoming reference also blocks it,
including a cascading foreign key.

1. Stop writes, disable both mounts and keep an independent recovery backup.
   For a new copy, use the same clean export for both inventories. For an
   existing database, copy the closed `active/ID/database.sqlite3` byte for
   byte to a private location outside `.schemii`. Stop if sidecars remain.
2. [Add that file as a snapshot](sqlite-snapshots.md#provision-and-enable)
   and start with `./start.sh --sqlite-snapshots --sqlite-writable`.
   The server selects a matching snapshot without requiring a snapshot
   profile or reader grant. After any write or an HTTP 409
   `working_backup_required` error, prepare a fresh match before review.

Schemii restores the snapshot in memory and rehearses the rebuild at
review and again before applying it. Leave the reported `requiredBytes`
free for replacement and journaling, plus 8 MiB in the app's scratch
space. Checks reserve no space. A rebuild can grow the database beyond
the 4 MiB limit for the next review.

### Review a rebuild in the diagram

1. Open **Design**, edit the table and choose **Save design**. Choose
   **Review changes** to compare the definitions, then **Review rebuild**.
2. Expand **Current and proposed definitions**. Check the table, row count,
   column mapping, additions, required space and backup verification.
   With review permission alone you can inspect the plan and close it.
3. To proceed, acknowledge that the original table will be dropped and
   replaced, then choose **Rebuild table**. **Cancel** leaves the copy intact.
4. After **Change committed**, choose **Inspect new baseline** to save a
   separate diagram. The original still shows the earlier schema.

### Import rows from a spreadsheet

Imports work with the snapshot mount disabled. Each batch allows 1–100 rows
and 256 KiB of decoded cell values. The database limits also apply after
insertion.

1. If Design is open, choose **Back to diagram**. Choose **Import rows**
   and select the **Destination table**.
2. Paste tab-separated cells, one row per line, without headers or quoting.
   Use `\N` for NULL, `\\N` for the literal text `\N` and lowercase hex pairs
   for BLOBs. The pasted text can be up to 1 MiB.
3. Check the destination for each input column. The initial order follows
   the table. Map every primary key, required column and column with a
   default. Omit only nullable columns without defaults. They receive NULL.
4. Choose **Preview rows**. Check the types, values and column order.
   Use **Edit rows** to correct a mapping or cell. To commit, choose the
   **Insert** button showing the row count. Wait for **Change committed**
   before starting another batch.

The server checks inserted values and verifies that existing rows remain
unchanged. `INSERT OR ABORT` rolls back the batch on conflict, even with
a replacement policy. Earlier committed batches remain.

### Ask the assistant about a working copy

For catalog questions, grant **AI** alongside Schemii access and **App tools**
on the working profile. A rebuild also needs **Review schema**, **Apply schema**
and **AI schema apply** on that same grant. Migration 0063 leaves the new
assistant write permission (`allow_ai_write`) off by default.

1. Open a Schemii workspace for the conversation. Select a personal OpenAI
   or Codex model. In **Assistant settings**, enable **Refresh workspace catalog**.
   For rebuild requests, also enable **Apply migration**.
2. Choose **Ask assistant** in the working diagram for readable schema
   information or in **Review table rebuild** for the exact reviewed change.
   Check the attachment before sending. It applies to the next message
   and its approval only. Choose **Remove working copy** to detach it.
3. On a rebuild proposal, choose **Dismiss** to decline or **Review action**
   to check the target, diagram revision, columns and warning. Choose
   **Rebuild working table** to confirm, even in automatic mode. After a
   confirmed commit, inspect the updated copy to save a new diagram.

The assistant can request only the attached rebuild. Every existing column
of that table must be readable. This attachment allows no row reads or
edits, imports, raw SQL or changes to the plan.

### Check an interrupted rebuild or import

In the same browser and account, open **Workspaces → File diagrams**.
Under **Saved diagrams**, open the original diagram marked **Pending change**
and choose **Check outcome**. This checks the receipt without resubmitting.
If an assistant approval is still pending, dismiss it in the conversation
and check again. If access was revoked, ask an administrator to restore it.
Schemii remembers the IDs needed to check an approval or write without
saving pasted rows. Keep the operation ID if the result stays
[uncertain](#if-the-outcome-stays-uncertain).

### Submit and check the result

For API imports, supply `batch` with a `table`, ordered distinct `columns`
and `rows` of cells in that order. Each cell has a `storageClass` and matching
`value`. Send `integer` as a signed 64-bit decimal string, `real` as a finite
numeric string, `text` as a string, `blob` as paired lowercase hex digits
and `null` as JSON null. Match the column type. For `NUMERIC`, use integers
or nonintegral reals.

Use POST under `/api/v1/schemii`. Include your `actorId` in review, apply,
status and disposition requests.

1. Open `/snapshot-workspaces` with `connectionId` and
   `expectedConnectionRevision`. Use the saved workspace ID, latest
   `revision` and original `fingerprint` after any design edits.
2. Send `expectedRevision`, `sourceFingerprint` and `operation` to
   `/snapshot-workspaces/{workspace_id}/working/review`. Use
   `migration_apply` for a rebuild or `bulk_import` with the batch. Check
   the table, columns, row count and additions against the saved design or
   batch. Save `reviewId` and `digest` privately.
3. To approve your own review, send its `digest` to
   `/working-reviews/{review_id}/apply`.
   Set `confirmed` to `true` for a destructive rebuild or `false` for an
   import. Include the identical typed batch for an import. Even a replay
   must match. The server rechecks authority and data under the writer
   lock. A stale plan needs a new review.
4. After an interruption, send only `actorId` to
   `/working-reviews/{review_id}/status` with the original account and
   grant. Confirm that `operationId` matches the review ID and `outcome` is
   `committed` before continuing. If `refreshBaseline` is true, reopen the
   profile as in step 1. Keep the reviewed workspace intact.

## If the outcome stays uncertain

Keep the operation ID and contact the database owner. **Do not retry the
write**, even with a new ID. A missing receipt also appears as uncertain.
Matching values, an unchanged schema or elapsed time cannot prove a commit.

Before writing, Schemii records an exclusive claim in PostgreSQL. An
unresolved claim blocks other Schemii writers by resource ID and by physical
file across profiles, workspaces and restarts. Only a definitive outcome for
that claim releases it. There is no manual unlock.

Preserve the original installation, metadata, receipts, profiles, workspaces,
inventory, file and journal together. Never retire or replace an affected
file, retarget or delete its workspace, edit receipts or destroy the instance.
The launcher does not check receipts before retirement. Stop all writers
before recovery and keep the original quarantined.

### Record an isolated recovery

For a timestamped uncertain claim, an administrator with account
provisioning permission can record one disposition in the same metadata
database. Uncertain 0053 receipts block all such dispositions.

1. Restore a trusted backup in isolation. Check integrity and expected data.
   Disable the working mount and [add the verified export](#add-and-start)
   under a fresh ID. Register a new profile, assign fresh grants and open
   a new workspace after the original claim. No previous write receipt may
   exist for the new file or ID.
2. As the administrator, prepare a review for the intended change on that
   new baseline. **Do not apply it yet.** The disposition requires your own
   current review and permission to execute it. A diagram alone cannot
   serve as the review.
3. POST to `/api/v1/schemii/working-reviews/{operation_id}/disposition` using
   the original operation ID, your `actorId`, the new `replacementReviewId`
   and `evidenceDigest` as 64 lowercase hex digits. Retain the underlying
   recovery evidence privately. Include the same batch for an import review.

`recorded` confirms only the audit entry. The operator verifies backup
provenance. The original stays locked and the replacement review stays
unapplied. If the original store cannot support this recovery, use a
separate installation with independent metadata, storage, grants and a
new reviewed baseline. A disposition cannot link separate installations.

## What the launcher checks

Each instance has a separate operator-controlled inventory. The application
alone receives its active directory at `/run/schemii/writable`. The operator
owns the manifest and database files. The application's supplementary group
allows file updates and journal creation. Sticky database directories protect
the operator-owned files from removal by the service.

The launcher reads only the manifest to select the bind and pin before
building. After stopping the previous service it verifies the inventory,
physical file identities and rollback headers. If that check or the service
probe fails, the old process has already stopped. Resolve the cause before
starting again, or start with the writable mount disabled for status access.

The serving process exclusively locks the active directory and each working
directory before probing. It keeps those locks until the last SQLite
connection closes, including during shutdown. A competing owner on the same
host gets `working_busy` even with a different metadata database. Stop the
other owner and confirm shutdown before restarting. This requires the same
local filesystem and kernel. Never share a writable mount across hosts or
start an older release while the store is in use. An operator list is still
available without taking the write lock.

The image probe checks access under the service identity and uses a
**disposable database** in each working directory to verify journal creation
and rollback. It never opens the working database through SQLite. A missing or
replaced file, unexpected directory entry or incompatible sidecar blocks
startup. Preserve the files for recovery. Never create a new file at a
missing path or edit the inventory to force a match. An overwrite that keeps
the same file identity cannot be distinguished from an ordinary edit. Use a
new ID for each replacement.

## Back up, retire and restore

Use these steps for routine maintenance only. If a write is unresolved,
[preserve the evidence](#if-the-outcome-stays-uncertain) instead.

1. Disable the writable mount or stop the named instance using
   `./start.sh --name research --stop`. Keep other writers and operator
   changes stopped. Check the intended installation and resource ID before
   copying anything.
2. Locate the operator store under the primary worktree's private
   `.schemii/sqlite-writable/`. The canonical store is `canonical/`.
   A named store is `isolated/NAME-TOKEN/` using that registration's private
   `.schemii/isolated/NAME/writable-store` selector. Record the store location
   privately. Reusing a name gets a new storage identity.
3. Back up the entire `active/ID/` directory with its sidecars, permissions
   and ownership. If a sidecar is unreadable, stop and preserve the store.
   Keep an independent copy and verify it before retirement.
   Use SQLite on an isolated copy to recover any hot journal, run
   `PRAGMA integrity_check` and confirm expected data. Export a clean,
   self-contained rollback-journal database outside the managed store.
   The 64 MiB input limit also applies to a restore. Plan for growth before
   relying on this path. [Metadata backup and recovery](recovery.md) covers
   PostgreSQL metadata separately.
4. To detach an old ID, run `./start.sh --writable-retire ID` with the
   appropriate `--name NAME` when applicable. Check `--writable-list`.
   Retirement moves the whole working directory to `retired/ID/` outside
   the mount, preserving the file and journal. It does not reclaim space.
5. Provision the verified export with `--writable-add`. A restore or
   replacement gets a **fresh ID**. Verify the new list before restarting
   with `--sqlite-writable`. Never overwrite an active database in place.

If publication is interrupted, inspect the inventory with the mount
disabled before repeating the command. Preserve the whole store when the
inventory and directories disagree. Use a clean installation and verified
exports if the original set cannot be verified.
