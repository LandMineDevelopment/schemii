# Operate SQLite working storage

Use this opt-in storage when you need a private working copy that can retain
changes across restarts. The application image checks the mount and its ability
to roll back a transaction. Provisioning creates no profile or grant.
[Register a profile and share it](#browse-and-edit-records) to let someone
browse the copy or correct a record. Schemii also supports linked diagrams
and review of proposed schema changes. Applying schema changes and importing
data are unavailable. For read-only SQL queries in Schemii, use
[managed snapshots](sqlite-snapshots.md).

With **Analytics** and the corresponding app permissions, authors can build
Schemoo models and Schemer dashboards on a working copy. AI tools in those
apps require separate authorization and are limited to permitted discovery
and analysis. The Schemii assistant cannot access working copies.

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

Migration 0060 preserves the save receipts introduced in 0053. Those
receipts lack physical file identity. **Any uncertain legacy receipt blocks
writes to every working copy sharing that metadata database**, including
receipts from deleted profiles. A new profile or resource in the same
installation cannot clear this quarantine.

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
read-only. There are no inserts, deletes, schema changes or SQL console for
working copies.

If a save is interrupted, reopen **Working copies** in the same browser
with the same account and select **Check outcome**. The browser remembers
the operation ID and row location, without saving your draft. Schemii checks
your current access before showing the result and reading the row again.
A failed refresh does not undo a committed save.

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
The launcher does not check receipts before retirement. If work must resume,
start from an independently verified backup in a separate installation with
fresh storage and grants. Keep the original quarantined.

## What the launcher checks

Each instance has a separate operator-controlled inventory. The application
alone receives its active directory at `/run/schemii/writable`. The operator
owns the manifest and database files. The application's supplementary group
allows file updates and journal creation. Sticky database directories protect
the operator-owned files from removal by the service.

The launcher checks the inventory, physical file identities and rollback
headers. The image probe checks access under the service identity and uses a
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
   and ownership. Keep an independent copy and verify it before retirement.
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
