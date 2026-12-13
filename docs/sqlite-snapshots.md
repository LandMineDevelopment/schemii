# Operate read-only SQLite snapshots

A normal `./start.sh` launch keeps PostgreSQL metadata and target behavior unchanged.
Use `--sqlite-snapshots` **on each start or rebuild** that should expose the
selected instance's approved snapshots. Provisioning and mounting grant no user
access. A managed read grant covers the **whole dataset**. Only provision data
suitable for that scope. The launcher provides no upload, live-file, SQL console
or database-editing workflow.

## Prepare a trusted copy

Use the [Linux launcher prerequisites](../README.md#installation), Python 3.10+
with SQLite 3.31+ on the host, and a local filesystem with reliable permissions,
atomic renames and directory sync. Use the same operator account throughout.
Keep input and storage private, on the launcher host, outside shared or writable
project assets. Never use a remote filesystem or a symlink in either path.

Export a consistent SQLite backup to an independent file or take a clean
offline copy after all writers close. Finish the **exported copy** in
rollback-journal mode, close it and keep it unchanged during import. Never
copy just the main file of an active database, discard a journal or strip WAL
state to pass validation. Recover the source with its owner before exporting
again. Use an absolute path to one regular file without hard links, up to 64 MiB.
The helper checks the file identity, journal mode and sidecars. On a private
copy it verifies that the page count times the page size matches the file size
exactly, then checks database integrity. Even a full trailing page prevents
publication and leaves the previous selection intact. The helper never opens
the original through SQLite.

## Provision and enable

For the canonical installation, with the snapshot mount disabled, run

```bash
./start.sh --snapshot-add /absolute/private/export.sqlite3 'Sample catalog'
./start.sh --snapshot-list
./start.sh --sqlite-snapshots
```

For a [named isolated instance](../README.md#isolated-local-instances), register
it first if needed. Use the same name for every subsequent action, including
after a port change.

```bash
./start.sh --name research --port auto
./start.sh --name research --snapshot-add /absolute/private/export.sqlite3 'Sample catalog'
./start.sh --name research --snapshot-list
./start.sh --name research --sqlite-snapshots
```

Management actions take no port. Omit the name only for the canonical installation.
Use a unique public label of 1–128 printable characters without surrounding
whitespace, path separators or URI schemes. Labels compare after Unicode NFKC
normalization and case folding. The listing verifies the selected files and
reports opaque ID, generation, UTC refresh time, read mode and public label.
Keep this inventory private. The first generation is 1. Each set supports up to
128 IDs and a 64 KiB UTF-8 manifest.

The launcher mounts only the selected physical directory into the application,
read-only at `/run/schemii/snapshots`, and sets `SCHEMII_SQLITE_SNAPSHOT_ROOT`
only for that service. The application runs as UID/GID 10001 with the operator's
primary group as a supplementary reader. SQLite scratch uses the application's
existing shared 16 MiB `/tmp` memory filesystem. Before replacing a running app,
the launcher probes the built image with its actual mounts and identity and
validates the registry. For each selected generation, the reader installs its
limits and authorizer on a pinned read-only connection and runs
`SELECT sqlite_version()`. This check creates no profile or grant. A failed
probe stops the launch.
Resolve the reported prerequisite and keep the previous deployment intact.
Wait for successful launcher health checks before relying on the new state.

## Refresh or retire

First revoke the old grants and disable the mount. A normal start without
`--sqlite-snapshots` removes it. For an isolated instance, `--name research --stop`
also works. This closes old worker handles before publication. An existing
snapshot-enabled container blocks changes, even if stopped but still present.
Use the exact ID from the listing in place of `ID` below.

```bash
./start.sh
./start.sh --snapshot-refresh ID /absolute/private/next.sqlite3
./start.sh --snapshot-list
./start.sh --sqlite-snapshots
```

Refresh preserves the ID and label and increments the generation, even for
identical content. Review the replacement and **create a new managed profile**
for the exact new generation, then explicitly regrant authorized readers.
Existing profiles never follow a refresh automatically. If profile management
is unavailable in the installed version, leave access disabled. Never edit
metadata directly to redirect saved work.

To retire a dataset, disable the mount as above and run
`./start.sh --snapshot-retire ID`. Confirm the ID is absent with
`./start.sh --snapshot-list`. Re-enable only if approved snapshots remain.
Retirement removes the ID from the published set. Profile deletion leaves files
alone. Neither action edits the operator's original.

## Storage, backup and recovery

All linked checkouts use the primary worktree's private
`.schemii/sqlite-snapshots/` directory. The canonical store is `canonical/`.
An isolated store is `isolated/NAME-TOKEN/` with its random token recorded in
`.schemii/isolated/NAME/snapshot-store`. Destroying an isolated registration
detaches the store. Reusing the name does not attach old data. Keep selectors
and previous sets outside the application mount.

Each change writes a complete new set, syncs it and atomically replaces the
store's private `current` selector. Budget space for another complete set
(up to 8 GiB plus manifest) per publication. Previous sets and interrupted
staging directories stay private and can consume disk until the operator
archives or removes them under the site's retention policy. Before cleanup,
disable the mount, quiesce operators, verify a separate backup, identify the
exact store and protect its selected directory. Never change a published file
in place, reuse a generation or point `current` at an older set.

1. **Back up metadata separately.** Follow [metadata recovery](recovery.md)
   for the canonical installation, including `--verify-backup`. Those commands
   do not back up or verify SQLite files. Save the snapshot inventory and the
   associated profile and grant decisions privately.
2. **Verify the target backup.** Quiesce changes. From the intended store,
   use the exact 32-hex name in `current` to identify the selected directory.
   Keep its manifest and every referenced file together on protected encrypted
   storage. Check each filename against the ID and generation, compare each
   file's SHA-256 with its private manifest entry before and after transfer,
   and retain independent trusted provenance. Checksums alone cannot establish
   authenticity. Rehearse importing verified copies into a separate named
   instance and check the listing and image probe.
3. **Recover deliberately.** Restore metadata on a fresh installation first
   when needed. Leave snapshots disabled. Verify the trusted target backup
   again, extract regular files outside managed storage and use `--snapshot-add`
   for each approved copy. Confirm the new IDs, labels and counts, enable
   explicitly, create fresh managed profiles and review grants before
   reissuing them. Reconcile saved work manually. Never copy a registration
   selector or republish old IDs over restored metadata.
4. **After an interruption**, inspect `--snapshot-list` before repeating an
   action. If the prior or new selection cannot be verified, leave the mount
   disabled, preserve both directories and recover verified data into a fresh
   installation or isolated instance. An unselected directory is never
   automatically promoted.
