# Operate read-only SQLite snapshots

A normal `./start.sh` launch keeps PostgreSQL metadata and target behavior unchanged.
Use `--sqlite-snapshots` **on each start or rebuild** that should expose the
selected instance's approved snapshots. Provisioning and mounting grant no user
access. **App tools** give direct access to the **whole dataset**. Readers can
query the copy from a saved diagram in Schemii. They cannot upload a file,
connect to a live database file or change the snapshot's schema or data.

With **Analytics** and the corresponding app permissions, authors can build
Schemoo models and Schemer dashboards. For dashboard viewing only, grant
Schemer viewing, **Analytics** on the matching profile and the dashboard
together. Leave **App tools** and **AI** off. Separately authorized AI tools
can discover and analyze permitted data.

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

## Register a snapshot and grant access

1. As an administrator, open **Databases** → **SQLite snapshots**. Under
   **Approved dataset**, match the label and generation to the operator's
   listing. Choose **Register snapshot**, then **Register**. The profile
   needs no path or password. For an existing profile, choose **Manage access**.
2. Choose **Test connection** to confirm read-only access to that generation.
   If the test fails, check the mount and use **Refresh** before sharing.
3. Choose a role or user under **Grant access through**, then **Review access**.
   You can also choose **Create role**. In the role's **Permissions** or the
   user's **Access**, enable **Schemii — schema design and SQL**. Under
   **SQLite snapshots**, check **Read** for the intended generation.
4. Review **Members** before choosing **Save role**. Every member gets read
   access to the whole dataset. For direct access, choose **Save user**.

Keep both permissions in the **same role** or give both directly to the user.
Permissions split across roles or between role and direct grants do not combine.

## Open a diagram and read rows

In Schemii, open **Workspaces** → **File diagrams**. If that option or the
profile is missing, ask the administrator to check the generation's availability
and both permissions. Under **Available profiles**, check the generation and
choose **Inspect** to read the `main` schema and create or reuse your diagram.
Move cards and choose **Save layout**.

Profiles marked **Working copy** also support linked diagrams. Choose
**Inspect** and then **Design**. After **Save design**, users with schema
change permission can choose **Review changes** to see which definitions
differ from the recorded schema. Review checks that the working copy still
matches that schema and never applies changes. If the schema has changed,
inspect the working copy again to start a new diagram. For row access,
open **Workspaces** → **Working copies**.

Under **Saved diagrams**, **Open** loads the saved catalog and layout even
when the mount is disabled, provided you still have access. No rows are saved.
**Compare** checks the schema against the original generation without changing
the diagram. If the schema changed, inspect again to save a separate diagram.

Live reads require access to that exact generation on the current mount.

- In **Explorer**, select an eligible table and choose **Browse rows**. You
  may see only part of the table. Without a stable key, row order can change
  on reload.
- In **Query**, enter one supported `SELECT` (up to 8 KiB of UTF-8) and
  choose **Run**. Try `SELECT * FROM "orders" LIMIT 50` with your table
  name. Use **Cancel** to stop a read. Leaving the diagram discards the draft.

Results are limited to 1,000 rows and 1 MiB including column names. If a query
exceeds either limit, select fewer columns or lower the `LIMIT`. Pages show
up to 50 rows. Results expire within two minutes. Paging does not extend the
time shown by **Expires at**. Use **Run** or **Reload rows** to read again.

## Edit and export a personal design

Open a saved diagram and choose **Design**. Each diagram has one personal
design in PostgreSQL metadata. It starts from the recorded schema. Changes
stay separate from the snapshot, its diagram and other readers' work. **Query**
and **Compare** continue to use the original generation.

1. Open **Definitions** and search by object or column. Select a table, view,
   index or trigger. Inspect its recorded SQL and native metadata.
2. Change the existing `CREATE` statement, keeping the object kind, name and
   owner. For example, add a column to a table or change a trigger condition.
   You can edit related definitions together. **Next draft** cycles through
   unsaved changes. SQLite manages automatic indexes and sequence tables.
   When reordering columns, name the destination columns in any affected
   trigger insert and list the source columns instead of using `SELECT *`
   in a dependent trigger or view. SQLite also uses all columns in a test
   like `(id, name) IN audit`. Write `(id, name) IN (SELECT account_id, actor FROM audit)`
   to preserve the comparison when the column order changes.
   If the editor cannot recover the original line endings, it pauses saving.
   Undo the edit or choose **Confirm LF** to accept line feeds for uncertain
   breaks in this draft. Changing line endings inside a quoted value changes
   its data. A draft can therefore look identical to the saved definition
   and still contain changes. Choose **Discard draft** to restore the saved SQL.
3. Choose **Save design** to validate the entire schema in a disposable,
   empty SQLite database. Correct any indicated definition and save again.
   A failed validation keeps your drafts and leaves the saved version intact.
4. Reopen **Design** to review the saved version. Choose **JSON** for a
   versioned schema document or **Creation SQL** to recreate that schema in
   an empty database. Neither download contains table rows. Definitions can
   include literal values and comments, so review them before sharing.

Save or discard drafts before downloading. A design and its diagram layout
share a revision. If another window saves first or the outcome is uncertain,
choose **Reload**, compare each conflict and choose **Keep my draft** or
**Discard draft**. Unsaved text is local to the open workspace.

Current permission to the original profile is required even when the mount
is offline. An incomplete schema, unsupported definition or unavailable
SQLite validator can prevent editing and SQL export. You can still download
the recorded JSON. Deleting the saved diagram also deletes its personal design.

## Export the retained rows

**Export CSV** includes the header and all retained rows across pages. If the
file exceeds 4 MiB, run a smaller query. The UTF-8 file uses commas, CRLF line
endings and double quotes around every field. Embedded quotes are doubled.
After parsing the CSV, `\N` means NULL and `\x` introduces the full BLOB in
lowercase hex.

In text, backslashes double and NUL becomes `\0`. The exporter prefixes
formula-like text and text starting with a tab, newline or apostrophe with
one apostrophe. It also prefixes text cells matching the numeric output
format, including `Infinity` and `NaN`. Text `42` becomes `'42` while the
number `42` stays `42`. Remove exactly one leading apostrophe from escaped
text before decoding backslashes.

## Revoke access or remove a profile

Disabling the mount or retiring a generation leaves saved grants in place.
Use **Manage access** → **Edit role** or **Edit user**, clear the generation's
**Read** checkbox and save. Check every direct and role grant. Clearing a role
grant affects all members. You can still revoke access while a generation is
unavailable. Save revocations separately and grant access only to available
generations. If access changed while editing, reopen the record and review
the current grants before saving.

After revocation, a reader who still has Schemii access can delete the
**Access revoked** entry but cannot open it. Before using **Remove profile**,
revoke all grants and have each owner delete their diagrams for that profile
with **Delete diagram**. The operator's copy stays intact.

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
